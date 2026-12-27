"""Health_Navi のテスト（画面なし・tkinter なしで動く）

実行: python -m unittest discover health_navi/tests
"""
import copy
import datetime as dt
import gzip
import io
import json
import os
import re
import shutil
import sys
import tempfile
import types
import unittest
import urllib.error
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import health_navi as h  # noqa: E402

D = dt.date(2026, 12, 20)


def rec(ts, **kw):
    return dict(kw, ts=ts)


class MergeTest(unittest.TestCase):
    def doc(self, **sec):
        d = h.new_doc()
        d.update(sec)
        return d

    def test_missing_is_not_deleted(self):
        """片方（同期の遅れた古いファイル）に無い記録を消さない"""
        base = self.doc(memo={"a": rec("1", text="x"), "b": rec("1", text="y")})
        out = h.merge_doc(base, copy.deepcopy(base), h.new_doc())
        self.assertEqual(out["memo"], base["memo"])

    def test_stale_file_does_not_win(self):
        base = self.doc(memo={"a": rec("5", text="新しい")})
        old = self.doc(memo={"a": rec("1", text="古い")})
        self.assertEqual(h.merge_doc(base, copy.deepcopy(base), old)["memo"]["a"]["text"], "新しい")

    def test_both_changed_other_fields(self):
        base = self.doc(memo={"a": rec("1", text="", cond=3)})
        mine = self.doc(memo={"a": rec("2", text="メモ", cond=3)})
        theirs = self.doc(memo={"a": rec("3", text="", cond=5)})
        r = h.merge_doc(base, mine, theirs)["memo"]["a"]
        self.assertEqual((r["text"], r["cond"]), ("メモ", 5))

    def test_both_wrote_memo(self):
        base = self.doc(memo={"a": rec("1", text="")})
        r = h.merge_doc(base, self.doc(memo={"a": rec("2", text="家")}), self.doc(memo={"a": rec("3", text="職場")}))
        self.assertEqual(set(r["memo"]["a"]["text"].split("\n")), {"家", "職場"})

    def test_delete_and_unknown_keys(self):
        base = self.doc(body={"a": rec("1", dt="2026-12-20", v={"weight": 60})}, 将来="残す")
        mine = copy.deepcopy(base)
        mine["body"]["a"].update({"del": "2", "ts": "2"})
        out = h.merge_doc(base, mine, base)
        self.assertEqual(out["body"]["a"]["del"], "2")
        self.assertEqual(out["将来"], "残す")

    def test_normalize_twice(self):
        d = {"garmin": {"2026-12-20": {"steps": 1, "未知": 2}}, "別": 1}
        a = copy.deepcopy(h.normalize(d))
        self.assertEqual(h.normalize(d), a)
        self.assertEqual((d["別"], d["garmin"]["2026-12-20"]["未知"]), (1, 2))
        with self.assertRaises(ValueError):
            h.normalize({"app": "ほか"})


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "health_navi.json")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def store(self):
        return h.Store(self.path, os.path.join(self.tmp, "local"))

    def test_two_pcs(self):
        a, b = self.store(), self.store()
        da = a.load()
        da["memo"]["1"] = h.touch({"text": "家"})
        a.save(da)
        db = b.load()
        db["memo"]["2"] = h.touch({"text": "職場"})
        b.save(db)
        self.assertTrue(a.changed_outside())
        da["memo"]["3"] = h.touch({"text": "家2"})
        out = a.save(da)
        self.assertEqual(set(out["memo"]), {"1", "2", "3"})
        # まとめた中身を画面側がまだ受け取っていなくても、次の保存で消えない
        self.assertEqual(set(a.save(da)["memo"]), {"1", "2", "3"})
        with open(self.path, "rb") as f, open(a.mirror, "rb") as g:
            self.assertEqual(f.read(), g.read())

    def test_broken_file(self):
        a = self.store()
        d = a.load()
        d["memo"]["1"] = h.touch({"text": "x"})
        a.save(d)
        with open(self.path, "w") as f:
            f.write('{"memo": ')
        b = self.store()
        self.assertEqual(b.load()["memo"], d["memo"])
        self.assertIn("壊れている", b.notice)
        b.save(b.load())
        self.assertTrue([f for f in os.listdir(self.tmp) if ".broken-" in f])

    def test_no_backup_left_raises(self):
        with open(self.path, "w") as f:
            f.write("x")
        with self.assertRaises(ValueError):
            self.store().load()

    def test_backup_and_fill(self):
        a = self.store()
        d = a.load()
        d["memo"]["1"] = h.touch({"text": "x"})
        a.backup(d)
        self.assertEqual(len(a.backups()), 4)   # 毎日・毎月 × データフォルダ・この PC
        now = h.new_doc()
        now["memo"]["2"] = {"text": "今"}
        self.assertEqual(h.fill_missing(now, a.read_backup(a.backups()[0])), 1)
        self.assertEqual(set(now["memo"]), {"1", "2"})
        with gzip.open(a.backups()[0]) as f:
            self.assertEqual(json.load(f)["memo"], d["memo"])


class BodyTest(unittest.TestCase):
    def test_manual_edit_and_delete_survive_sync(self):
        d = h.new_doc()
        self.assertTrue(h.body_put(d, "2026-12-20T07:00", {"weight": 60.0}, "HP"))
        self.assertFalse(h.body_put(d, "2026-12-20T07:00", {"weight": 60.0}, "HP"))
        r = d["body"]["2026-12-20T07:00"]
        r["man"] = {"weight": 61.0, "muscle": None}
        h.body_put(d, "2026-12-20T07:00", {"weight": 59.0, "muscle": 45.0}, "HP")
        self.assertEqual((h.body_val(r, "weight"), h.body_val(r, "muscle")), (61.0, 45.0))
        r["del"] = "x"
        h.body_put(d, "2026-12-20T07:00", {"weight": 58.0}, "HP")
        self.assertEqual(h.daily_table(d), {})

    def test_date_only_joins_same_day(self):
        d = h.new_doc()
        h.body_put(d, "2026-12-20T07:00", {"weight": 60.0, "fat": 20.0}, "HP")
        h.body_put(d, "2026-12-20", {"muscle": 45.0}, "表")
        self.assertEqual(len(d["body"]), 1)
        d["settings"]["main"] = {"height": 170}
        t = h.daily_table(d)["2026-12-20"]
        self.assertAlmostEqual(t["fatmass"], 12.0)
        self.assertAlmostEqual(t["bmi"], 60 / 2.89)

    def test_first_measure_of_day(self):
        d = h.new_doc()
        h.body_put(d, "2026-12-20T21:00", {"weight": 61.0, "fat": 19.0}, "HP")
        h.body_put(d, "2026-12-20T07:00", {"weight": 60.0}, "HP")
        t = h.daily_table(d)["2026-12-20"]
        self.assertEqual((t["weight"], t["fat"]), (60.0, 19.0))

    def test_parse_table(self):
        rows, cols = h.parse_table("測定データ\n測定日,時刻,体重（kg）,体脂肪率(%),筋肉量(kg),筋肉スコア,内臓脂肪レベル\n"
                                   "2026/12/20,午後7:05,６０．５,18.2%,45.1,1,7.5\n合計,,,,,,\n2026年12月21日,,60.1,,,,\n")
        self.assertEqual(rows, [("2026-12-20T19:05", {"weight": 60.5, "fat": 18.2, "muscle": 45.1, "visceral": 7.5}),
                                ("2026-12-21", {"weight": 60.1})])
        self.assertEqual(cols, ["体重", "体脂肪率", "筋肉量", "内臓脂肪レベル"])
        self.assertEqual(h.parse_table("日付\t体重\n2026-12-20 07:10\t60")[0], [("2026-12-20T07:10", {"weight": 60.0})])
        with self.assertRaises(ValueError):
            h.parse_table("a,b\n1,2")


class JudgeTest(unittest.TestCase):
    def table(self, key, v, today):
        t = {h.iso(D - dt.timedelta(days=i)): {key: v + (i % 3 - 1) * h.METRICS[key]["sd"]} for i in range(1, 29)}
        t[h.iso(D)] = {key: today}
        return t

    def test_direction(self):
        self.assertEqual(h.judge(self.table("rhr", 50, 58), "rhr", D)[0], "bad")
        self.assertEqual(h.judge(self.table("rhr", 50, 45), "rhr", D)[0], "good")
        self.assertEqual(h.judge(self.table("hrv", 50, 30), "hrv", D)[0], "bad")
        self.assertEqual(h.judge(self.table("hrv", 50, 50), "hrv", D)[0], "usual")
        self.assertEqual(h.judge(self.table("weight", 60, 62), "weight", D)[0], "high")

    def test_needs_7_days(self):
        t = {h.iso(D - dt.timedelta(days=i)): {"hrv": 50} for i in range(0, 7)}
        self.assertEqual(h.judge(t, "hrv", D), (None, None))

    def test_unfinished_day_uses_yesterday(self):
        t = self.table("steps", 8000, 100)
        self.assertEqual(h.latest_day(t, "steps", D), D - dt.timedelta(days=1))
        self.assertEqual(h.latest_day(self.table("hrv", 50, 50), "hrv", D), D)

    def test_weekly(self):
        t = {"2026-12-14": {"load": 100, "steps": 1000}, "2026-12-16": {"load": 50, "steps": 3000}}
        s = h.series(t, ("load", "steps"), dt.date(2026, 12, 14), D, True)
        self.assertEqual(s, [(dt.date(2026, 12, 14), {"load": 150, "steps": 2000})])

    def test_pearson(self):
        self.assertAlmostEqual(h.pearson([(1, 2), (2, 4), (3, 6)]), 1)
        self.assertIsNone(h.pearson([(1, 2), (1, 3), (1, 4)]))


class HealthPlanetTest(unittest.TestCase):
    def test_fetch_chunks_and_refresh(self):
        hp = h.HealthPlanet(dict(client_id="i", client_secret="s", access="old", refresh="r", expires=9e12))
        calls = []

        def fake(url, data=None):
            calls.append((url, data))
            if data:
                self.assertEqual(data["grant_type"], "refresh_token")
                return {"access_token": "new", "expires_in": 2592000}
            if "access_token=old" in url:
                raise urllib.error.HTTPError(url, 401, "", {}, io.BytesIO())
            f = re.search(r"from=(\d{8})", url)[1]
            return {"data": [{"date": f + "0712", "keydata": "60.50", "model": "x", "tag": "6021"},
                             {"date": f + "0712", "keydata": "18.20", "model": "x", "tag": "6022"},
                             {"date": f + "0712", "keydata": "", "model": "x", "tag": "6021"}]}
        with mock.patch.object(h.HealthPlanet, "_open", side_effect=fake):
            out = hp.fetch(dt.date(2026, 1, 1), dt.date(2026, 4, 30))
        self.assertEqual(out, [("2026-01-01T07:12", {"weight": 60.5, "fat": 18.2}),
                               ("2026-03-22T07:12", {"weight": 60.5, "fat": 18.2})])
        self.assertEqual((hp.c["access"], hp.c["refresh"]), ("new", "r"))


class GarminTest(unittest.TestCase):
    """応答の形は garminconnect 0.3.23 の説明・typed.py に合わせた作り物"""

    def setUp(self):
        m = types.ModuleType("garminconnect")
        for n in ("GarminConnectTooManyRequestsError", "GarminConnectAuthenticationError"):
            setattr(m, n, type(n, (Exception,), {}))
        self.m = m
        p = mock.patch.dict(sys.modules, garminconnect=m)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(h.time, "sleep")
        p.start()
        self.addCleanup(p.stop)
        g = self.g = mock.Mock()
        g.get_daily_summaries.return_value = {"data": [{"calendarDate": "2026-12-20", "totalSteps": 8000, "restingHeartRate": 49,
                                                        "averageStressLevel": -1, "bodyBatteryHighestValue": 90, "bodyBatteryLowestValue": 20}]}
        g.get_sleep_daily.return_value = [{"calendarDate": "2026-12-20", "values": {
            "totalSleepTimeInSeconds": 25200, "deepTime": 3600, "lightTime": 16200, "remTime": 5400, "awakeTime": 600, "sleepScore": 80}}]
        g.get_hrv_data_range.return_value = {"hrvSummaries": [{"calendarDate": "2026-12-20", "lastNightAvg": 50}]}
        g.get_training_readiness_range.return_value = [
            {"calendarDate": "2026-12-20", "timestampLocal": "2026-12-20T18:00", "score": 30},
            {"calendarDate": "2026-12-20", "timestampLocal": "2026-12-20T06:00", "score": 75}]
        g.get_max_metrics_range.return_value = [{"generic": {"calendarDate": "2026-12-20", "vo2MaxPreciseValue": 48.3}}]
        g.get_activities_by_date.return_value = [{"activityId": 9, "startTimeLocal": "2026-12-20 06:30:00", "duration": 1800,
                                                  "distance": 5000, "activityType": {"typeKey": "running"}, "activityTrainingLoad": 88.2}]
        self.s = h.GarminSource("/nonexistent")
        self.s.g = g

    def test_fetch(self):
        days, acts, errs = self.s.fetch(D, D)
        self.assertEqual(errs, [])
        self.assertEqual(days["2026-12-20"], dict(steps=8000, rhr=49, bb_high=90, bb_low=20, sleep=7, deep=1, light=4.5, rem=1.5,
                                                  awake=.167, score=80, hrv=50, readiness=75, vo2=48.3))
        self.assertEqual((acts["9"]["min"], acts["9"]["km"], acts["9"]["load"]), (30, 5, 88.2))
        self.g.get_sleep_data.assert_not_called()

    def test_falls_back_to_single_days(self):
        self.g.get_sleep_daily.return_value = []
        self.g.get_daily_summaries.side_effect = RuntimeError("404")
        self.g.get_user_summary.return_value = {"totalSteps": 5}
        self.g.get_sleep_data.return_value = {"dailySleepDTO": {"sleepTimeSeconds": 25200, "deepSleepSeconds": 3600, "lightSleepSeconds": 0,
                                                               "remSleepSeconds": 0, "sleepScores": {"overall": {"value": 71}}}}
        days, _, errs = self.s.fetch(D, D)
        self.assertEqual((days["2026-12-20"]["steps"], days["2026-12-20"]["score"]), (5, 71))
        self.assertEqual([e[0] for e in errs], ["歩数・心拍・ストレス"])

    def test_day_without_watch_is_not_an_error(self):
        self.g.get_daily_summaries.return_value = {"data": []}
        self.g.get_user_summary.side_effect = RuntimeError("No data received")
        self.assertEqual(self.s.fetch(D, D)[2], [])

    def test_rate_limit_keeps_what_was_read(self):
        self.g.get_hrv_data_range.side_effect = self.m.GarminConnectTooManyRequestsError()
        days, _, errs = self.s.fetch(D, D)
        self.assertEqual(days["2026-12-20"]["steps"], 8000)
        self.assertIn("止められ", errs[0][1])

    def test_expired(self):
        self.g.get_daily_summaries.side_effect = self.m.GarminConnectAuthenticationError()
        with self.assertRaises(h.GarminSource.NeedLogin):
            self.s.fetch(D, D)


class SourceTest(unittest.TestCase):
    def test_version_and_end(self):
        with open(os.path.join(ROOT, "health_navi.py"), encoding="utf-8") as f:
            s = f.read()
        self.assertEqual(re.search(r"VERSION ([\d.]+)", s)[1], h.APP_VERSION)
        self.assertTrue(s.rstrip().endswith("# END OF FILE"))


if __name__ == "__main__":
    unittest.main()
