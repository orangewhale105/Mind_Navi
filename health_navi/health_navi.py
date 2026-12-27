#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Health_Navi（PC版）  VERSION 1.0  最終更新日 2026-12-27
# 1ファイル構成・標準ライブラリ（tkinter）のみで起動。Garmin の自動取り込みだけ garminconnect を使う
"""
Health_Navi — Garmin（Garmin Connect）と タニタ体組成計（Health Planet）の記録を1つの画面で見るツール

起動:
    python health_navi.py            # ふつうに開く
    python health_navi.py --demo     # 見本（ダミーデータ。保存しない）

データの入り方:
    Garmin        : garminconnect（非公式のライブラリ。Python 3.12 以上）で取り込む
    Health Planet : 公式 API（体重・体脂肪率だけ。筋肉量などは API では提供されない）
    そのほか      : 「体組成の記録」に直接入力、または表（CSV・コピーした表）の取り込み

データ形式（1つの JSON。くわしくは README.md）:
    garmin / memo : 日付 → 記録     body / acts : id → 記録     settings : {"main": 記録}
    どの記録も ts（最後に変えた時刻・UTC）を持つ。消したものは del を付けるだけで、中身は残す
"""

import copy
import csv
import datetime as dt
import gzip
import hashlib
import importlib.util
import io
import json
import math
import os
import queue
import random
import re
import shutil
import socket
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid

APP_VERSION = "1.0"
FORMAT = 1
HOME = os.path.expanduser("~")
CONF_PATH = os.path.join(HOME, ".health_navi.json")          # この PC の設定・ログイン情報（データではない）
GARMIN_TOKENS = os.path.join(HOME, ".health_navi_garmin")    # Garmin のログインの控え（パスワードは入らない）
LOCAL_BACKUPS = os.path.join(HOME, ".health_navi_backups")
DATA_NAME = "health_navi.json"
SECTIONS = ("garmin", "memo", "body", "acts", "settings")

# ---------------------------------------------------------------- 項目
# good：1＝高いほど良い、-1＝低いほど良い、0＝良し悪しを決めない　　sd：「いつもの範囲」の幅の下限
# partial：1日が終わるまで値が決まらない（今日の値でなく、きのうの値で判定する）
METRICS = {
    "weight":    dict(name="体重", unit="kg", dec=1, good=0, src="tanita", sd=0.3),
    "fat":       dict(name="体脂肪率", unit="%", dec=1, good=0, src="tanita", sd=0.4),
    "fatmass":   dict(name="体脂肪量", unit="kg", dec=1, good=0, src="tanita", sd=0.3),
    "bmi":       dict(name="BMI", unit="", dec=1, good=0, src="tanita", sd=0.1),
    "muscle":    dict(name="筋肉量", unit="kg", dec=1, good=0, src="tanita", sd=0.3),
    "visceral":  dict(name="内臓脂肪レベル", unit="", dec=1, good=0, src="tanita", sd=0.5),
    "bmr":       dict(name="基礎代謝", unit="kcal", dec=0, good=0, src="tanita", sd=15),
    "bodyage":   dict(name="体内年齢", unit="才", dec=0, good=0, src="tanita", sd=1),
    "bone":      dict(name="推定骨量", unit="kg", dec=1, good=0, src="tanita", sd=0.1),
    "water":     dict(name="体水分率", unit="%", dec=1, good=0, src="tanita", sd=0.5),
    "sleep":     dict(name="睡眠時間", unit="時間", dec=1, good=1, src="garmin", sd=0.5),
    "score":     dict(name="睡眠スコア", unit="点", dec=0, good=1, src="garmin", sd=4),
    "hrv":       dict(name="心拍変動（HRV）", unit="ms", dec=0, good=1, src="garmin", sd=3),
    "rhr":       dict(name="安静時心拍", unit="bpm", dec=0, good=-1, src="garmin", sd=1.5),
    "bb_high":   dict(name="ボディバッテリー最高", unit="", dec=0, good=1, src="garmin", sd=5),
    "bb_low":    dict(name="ボディバッテリー最低", unit="", dec=0, good=1, src="garmin", sd=5, partial=True),
    "stress":    dict(name="ストレス", unit="", dec=0, good=-1, src="garmin", sd=3, partial=True),
    "readiness": dict(name="トレーニングレディネス", unit="点", dec=0, good=1, src="garmin", sd=6),
    "load":      dict(name="運動負荷", unit="", dec=0, good=0, src="garmin", sd=15, partial=True),
    "act_min":   dict(name="運動時間", unit="分", dec=0, good=0, src="garmin", sd=10, partial=True),
    "steps":     dict(name="歩数", unit="歩", dec=0, good=1, src="garmin", sd=800, partial=True),
    "kcal":      dict(name="活動カロリー", unit="kcal", dec=0, good=0, src="garmin", sd=60, partial=True),
    "vo2":       dict(name="VO2 Max", unit="", dec=1, good=1, src="garmin", sd=0.5),
    "spo2":      dict(name="血中酸素", unit="%", dec=0, good=1, src="garmin", sd=1),
    "cond":      dict(name="体調（自分の記録）", unit="", dec=0, good=1, src="self", sd=0.5),
}
WEEK_SUM = ("load", "act_min")
SLEEP_PARTS = (("deep", "深い"), ("light", "浅い"), ("rem", "レム"), ("awake", "目覚め"))
COND = {5: "とても良い", 4: "良い", 3: "ふつう", 2: "悪い", 1: "とても悪い"}
BODY_FIELDS = ("weight", "fat", "muscle", "visceral", "bmr", "bodyage", "bone", "water")
BODY_RANGE = {"weight": (10, 300), "fat": (1, 75), "muscle": (5, 150), "visceral": (0.5, 60), "bmr": (300, 5000),
              "bodyage": (5, 120), "bone": (0.3, 10), "water": (20, 85)}
BASE_DAYS, BASE_MIN = 28, 7     # 「いつも」＝その日より前の28日。7日分に足りなければ判定しない

ACT_NAMES = {
    "running": "ランニング", "treadmill_running": "トレッドミル", "trail_running": "トレイルラン", "walking": "ウォーキング",
    "hiking": "ハイキング", "cycling": "サイクリング", "indoor_cycling": "室内サイクリング", "road_biking": "ロードバイク",
    "lap_swimming": "プール水泳", "open_water_swimming": "オープンウォーター水泳", "strength_training": "筋トレ",
    "yoga": "ヨガ", "pilates": "ピラティス", "indoor_cardio": "有酸素運動", "hiit": "HIIT", "elliptical": "エリプティカル",
    "breathwork": "呼吸法", "meditation": "瞑想", "golf": "ゴルフ", "tennis_v2": "テニス", "mountaineering": "登山",
}


# ================================================================ 小さな道具
def utcnow():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def iso(d):
    return d.isoformat()


def day(s):
    return dt.date(int(s[:4]), int(s[5:7]), int(s[8:10]))


def num(x):
    """数にできれば数、できなければ None（bool・NaN・文字は数にしない）"""
    if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x):
        return None
    return x


def pos(x):
    x = num(x)
    return x if x is not None and x > 0 else None


def nz(x):
    """0以上なら数（Garmin は測れていない日のストレスなどを -1・-2 で返す）"""
    x = num(x)
    return x if x is not None and x >= 0 else None


def fmt(key, v, unit=True):
    if v is None:
        return "―"
    m = METRICS[key]
    if key == "cond":
        return COND.get(int(round(v)), "―")
    if key == "sleep":
        t = int(round(v * 60))
        return f"{t // 60}時間{t % 60:02d}分"
    s = f"{v:,.{m['dec']}f}"
    return s + ((" " if m["unit"].isascii() else "") + m["unit"] if unit and m["unit"] else "")


# ================================================================ データ（読み替え・まとめ・集計）
def new_doc():
    d = {"app": "Health_Navi", "format": FORMAT}
    for s in SECTIONS:
        d[s] = {}
    return d


def normalize(doc):
    """足りない入れ物を足すだけ。何度呼んでも同じ結果で、知らない項目は消さない"""
    if not isinstance(doc, dict):
        raise ValueError("Health_Navi のデータではありません")
    if doc.get("app") not in (None, "Health_Navi"):
        raise ValueError("ほかのソフトのデータファイルです")
    doc.setdefault("app", "Health_Navi")
    doc.setdefault("format", FORMAT)
    for s in SECTIONS:
        if s not in doc:
            doc[s] = {}
        elif not isinstance(doc[s], dict):
            raise ValueError(f"データの形が違います（{s}）")
    return doc


def touch(rec):
    rec["ts"] = utcnow()
    return rec


def _merge_fields(base, new, old, both):
    """new（新しい方）を優先し、new に無い項目は old から足す。両方が変えていれば、片方だけ変えた項目はその変更を残す"""
    out = dict(old)
    for k, v in new.items():
        if k not in old or old[k] == v:
            out[k] = v
            continue
        o = old[k]
        b = base.get(k) if isinstance(base, dict) else None
        if isinstance(v, dict) and isinstance(o, dict):
            out[k] = _merge_fields(b, v, o, both)
        elif both and k != "ts" and isinstance(base, dict) and v == b:
            out[k] = o
        elif both and k == "text" and v and o and v != o:
            out[k] = v if o in v else o if v in o else o + "\n" + v   # 両方で書いたメモは両方残す
        else:
            out[k] = v
    return out


def merge_rec(base, mine, theirs):
    if mine == theirs:
        return mine
    if not isinstance(mine, dict) or not isinstance(theirs, dict):
        return mine
    tm, tt = str(mine.get("ts") or ""), str(theirs.get("ts") or "")
    new, old = (mine, theirs) if tm >= tt else (theirs, mine)
    tb = str(base.get("ts") or "") if isinstance(base, dict) else ""
    both = isinstance(base, dict) and tm > tb and tt > tb
    return _merge_fields(base, new, old, both)


def merge_doc(base, mine, theirs):
    """base（前に読んだ中身）・mine（この PC）・theirs（ファイル）をまとめる。
    片方に無いことは「消した」とみなさない（消すときは del を付ける）ので、同期の遅れで消えることがない"""
    base = base or {}
    out = dict(theirs)
    out.update({k: v for k, v in mine.items() if k not in SECTIONS})
    for s in SECTIONS:
        a, b, c = mine.get(s) or {}, theirs.get(s) or {}, base.get(s) or {}
        sec = {}
        for k in list(b) + [k for k in a if k not in b]:
            sec[k] = a[k] if k not in b else b[k] if k not in a else merge_rec(c.get(k), a[k], b[k])
        out[s] = sec
    return out


def fill_missing(doc, old):
    """バックアップから、今は無い記録・項目だけを足す（今の入力は変えない）。足した数を返す"""
    n = 0

    def fill(a, b):
        nonlocal n
        for k, v in b.items():
            if k not in a:
                a[k] = copy.deepcopy(v)
                n += 1
            elif isinstance(a[k], dict) and isinstance(v, dict):
                fill(a[k], v)
    for s in SECTIONS:
        fill(doc[s], old.get(s) or {})
    return n


def body_val(rec, key):
    """手で直した値（man）が優先。man が None なら「空にした」"""
    man = rec.get("man") or {}
    return man[key] if key in man else (rec.get("v") or {}).get(key)


def body_put(doc, stamp, vals, src):
    """測定を1件入れる。stamp＝'YYYY-MM-DDTHH:MM' か 'YYYY-MM-DD'（時刻なし）。手で直した値・消した記録には触らない。変わったら True"""
    vals = {k: v for k, v in vals.items() if v is not None}
    if not vals:
        return False
    body = doc["body"]
    rid = stamp
    if rid not in body:
        same = sorted((r.get("dt") or "", k) for k, r in body.items() if not r.get("del")
                      and (r.get("dt") == stamp if len(stamp) > 10 else (r.get("dt") or "")[:10] == stamp))
        if same:
            rid = same[0][1]
    rec = body.get(rid)
    if rec is None:
        body[rid] = touch({"dt": stamp, "src": src, "v": vals})
        return True
    v, man = rec.setdefault("v", {}), rec.get("man") or {}
    for k, x in vals.items():       # もともと値が無く「空」と記録されただけの項目は、取り込んだ値で埋める
        if k in man and man[k] is None and v.get(k) is None:
            man[k] = x
    if all(v.get(k) == x for k, x in vals.items()):
        return False
    v.update(vals)
    touch(rec)
    return True


def rec_put(doc, section, key, vals):
    """取り込んだ値を足す（None では上書きしない）。変わったときだけ ts を新しくする"""
    vals = {k: v for k, v in vals.items() if v is not None}
    if not vals:
        return False
    rec = doc[section].setdefault(key, {})
    if all(rec.get(k) == v for k, v in vals.items()):
        return False
    rec.update(vals)
    touch(rec)
    return True


def daily_table(doc):
    """日付 → {項目: 値}。体組成は、その日のいちばん早い測定（朝）を項目ごとに使う"""
    out = {}
    for d, r in doc["garmin"].items():
        if r.get("del"):
            continue
        o = out.setdefault(d, {})
        for k, v in r.items():
            if num(v) is not None:
                o[k] = v
        if any(o.get(k) is not None for k in ("deep", "light", "rem")) and o.get("sleep") is None:
            o["sleep"] = sum(o.get(k) or 0 for k in ("deep", "light", "rem"))
    height = num((doc["settings"].get("main") or {}).get("height"))
    for r in sorted((r for r in doc["body"].values() if not r.get("del") and r.get("dt")), key=lambda r: r["dt"]):
        o = out.setdefault(r["dt"][:10], {})
        for k in BODY_FIELDS:
            v = num(body_val(r, k))
            if v is not None:
                o.setdefault(k, v)
    for o in out.values():
        if o.get("weight") and o.get("fat"):
            o["fatmass"] = o["weight"] * o["fat"] / 100
        if o.get("weight") and height:
            o["bmi"] = o["weight"] / (height / 100) ** 2
    for a in doc["acts"].values():
        if a.get("del") or not a.get("start"):
            continue
        o = out.setdefault(a["start"][:10], {})
        o["load"] = o.get("load", 0) + (num(a.get("load")) or 0)
        o["act_min"] = o.get("act_min", 0) + (num(a.get("min")) or 0)
    for d, r in doc["memo"].items():
        if num(r.get("cond")):
            out.setdefault(d, {})["cond"] = r["cond"]
    return out


def baseline(table, key, d):
    """その日より前の28日の (平均, 標準偏差)。7日分に足りなければ None"""
    vals = []
    for i in range(1, BASE_DAYS + 1):
        v = table.get(iso(d - dt.timedelta(days=i)), {}).get(key)
        if v is not None:
            vals.append(v)
    if len(vals) < BASE_MIN:
        return None
    m = sum(vals) / len(vals)
    sd = math.sqrt(sum((v - m) ** 2 for v in vals) / (len(vals) - 1))
    return m, max(sd, METRICS[key]["sd"])


def judge(table, key, d):
    """(状態, 平均との差)。状態：bad 注意／warn やや注意／good 良い／usual いつもどおり／high・low（良し悪しを決めない項目）／None 判定できない"""
    v = table.get(iso(d), {}).get(key)
    b = baseline(table, key, d)
    if v is None or b is None:
        return None, None
    diff = v - b[0]
    z = diff / b[1]
    good = METRICS[key]["good"]
    if abs(z) < 1:
        return "usual", diff
    if good == 0:
        return ("high" if z > 0 else "low"), diff
    g = z * good
    return ("good" if g > 0 else "bad" if g <= -2 else "warn"), diff


def latest_day(table, key, today, back=3):
    """判定に使う日：今日（1日が終わらないと決まらない項目はきのう）から back 日前までで、値のあるいちばん新しい日"""
    first = 1 if METRICS[key].get("partial") else 0
    for i in range(first, back + 1):
        d = today - dt.timedelta(days=i)
        if table.get(iso(d), {}).get(key) is not None:
            return d
    return None


def moving_avg(table, key, d, days=7):
    vals = [v for i in range(days) for v in [table.get(iso(d - dt.timedelta(days=i)), {}).get(key)] if v is not None]
    return sum(vals) / len(vals) if vals else None


def series(table, keys, start, end, weekly):
    """[(日付, {項目: 値})]。weekly なら月曜始まりの週ごとの平均（運動負荷・運動時間は合計）"""
    if not weekly:
        return [(d, {k: table.get(iso(d), {}).get(k) for k in keys})
                for d in (start + dt.timedelta(days=i) for i in range((end - start).days + 1))]
    out = []
    mon = start - dt.timedelta(days=start.weekday())
    while mon <= end:
        rows = [table.get(iso(mon + dt.timedelta(days=i)), {}) for i in range(7)
                if start <= mon + dt.timedelta(days=i) <= end]
        o = {}
        for k in keys:
            vs = [r[k] for r in rows if r.get(k) is not None]
            o[k] = None if not vs else sum(vs) if k in WEEK_SUM else sum(vs) / len(vs)
        out.append((mon, o))
        mon += dt.timedelta(days=7)
    return out


def pearson(pts):
    n = len(pts)
    if n < 3:
        return None
    mx, my = sum(p[0] for p in pts) / n, sum(p[1] for p in pts) / n
    sx = sum((p[0] - mx) ** 2 for p in pts)
    sy = sum((p[1] - my) ** 2 for p in pts)
    if sx <= 1e-12 or sy <= 1e-12:
        return None
    return sum((p[0] - mx) * (p[1] - my) for p in pts) / math.sqrt(sx * sy)


def nice_ticks(lo, hi, n=3):
    if hi <= lo:
        hi = lo + 1
    raw = (hi - lo) / n
    mag = 10 ** math.floor(math.log10(raw))
    step = next(s * mag for s in (1, 2, 2.5, 5, 10) if s * mag >= raw * 0.999)
    a = math.ceil(lo / step - 1e-9)
    out = []
    while a * step <= hi + step * 1e-6:
        out.append(a * step)
        a += 1
    return out


# ================================================================ ファイル（保存・バックアップ）
def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_atomic(path, data, private=False):
    """途中で止まっても前の中身が残るように、別名で書いてから入れ替える"""
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600 if private else 0o644)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        for i in range(5):   # Google ドライブが同期中につかんでいることがある
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if i == 4:
                    raise
                time.sleep(0.2 * (i + 1))
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def dumps(doc):
    return json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def pc_name():
    return re.sub(r"[^\w\-]", "_", socket.gethostname() or "pc")


class Store:
    """データファイル1つの読み書き。save は画面と別の処理から呼んでよい"""

    def __init__(self, path, local_backups=LOCAL_BACKUPS):
        self.path = path
        self.base = None        # 前に読んだ／書いた中身（3方向のまとめに使う）
        self.sig = None
        self.lock = threading.Lock()
        self.notice = None
        self.dirs = [os.path.join(os.path.dirname(path), "Health_Navi_backups", pc_name()),
                     os.path.join(local_backups, hashlib.md5(os.path.abspath(path).encode()).hexdigest()[:8])]

    @property
    def mirror(self):
        return self.path[:-5] + ".backup.json"

    def _sig(self):
        try:
            st = os.stat(self.path)
            return st.st_mtime_ns, st.st_size
        except FileNotFoundError:
            return None

    def changed_outside(self):
        try:
            return self._sig() not in (None, self.sig)
        except OSError:
            return False

    def load(self):
        """読む。壊れていれば、同じ中身のバックアップ・世代のバックアップから開く（壊れたファイルは別名で残す）"""
        if not os.path.exists(self.path):
            if not os.path.exists(self.mirror) and not self.backups():
                return new_doc()
            err = "データファイルが見つからない"
        else:
            sig = self._sig()
            try:
                doc = normalize(load_json(self.path))
                self.base, self.sig = copy.deepcopy(doc), sig
                return doc
            except (ValueError, UnicodeDecodeError):
                err = "データファイルが壊れている"
        for p in [self.mirror] + self.backups():
            try:
                doc = normalize(self.read_backup(p))
            except (OSError, ValueError, EOFError):
                continue
            self.notice = f"{err}ため、バックアップ（{os.path.basename(p)}）から開きました。"
            return doc
        raise ValueError(f"{err}うえ、使えるバックアップもありません：{self.path}")

    def save(self, mine):
        """ファイルが外で変わっていたらまとめてから書く。書いた中身を返す（mine は変えない）"""
        with self.lock:
            sig = self._sig()
            # 前の保存でまとめた中身が、まだ mine に入っていないことがある
            out = merge_doc(self.base, mine, self.base) if self.base else mine
            if sig is not None and sig != self.sig:
                try:
                    out = merge_doc(self.base, out, normalize(load_json(self.path)))
                except (ValueError, UnicodeDecodeError):   # 壊れたファイルは残してから書く
                    shutil.copy2(self.path, f"{self.path[:-5]}.broken-{time.strftime('%Y%m%d-%H%M%S')}.json")
            data = dumps(out)
            write_atomic(self.path, data)
            self.sig = self._sig()
            self.base = json.loads(data)
            try:
                write_atomic(self.mirror, data)
            except OSError:
                pass
            return self.base

    # --- 世代のバックアップ（データフォルダと、この PC の両方。毎日14・毎月は消さない）
    def backup(self, doc):
        data = gzip.compress(dumps(doc), 6, mtime=0)
        for d in self.dirs:
            try:
                os.makedirs(d, exist_ok=True)
                for name in (time.strftime("day-%Y-%m-%d.json.gz"), time.strftime("month-%Y-%m.json.gz")):
                    p = os.path.join(d, name)
                    if not os.path.exists(p):
                        write_atomic(p, data)
                for old in sorted(f for f in os.listdir(d) if f.startswith("day-") and f.endswith(".gz"))[:-14]:
                    os.remove(os.path.join(d, old))
            except OSError:
                pass

    def backups(self):
        """新しい順（ほかの PC が書いたものも）"""
        out = []
        for root in (os.path.dirname(self.dirs[0]), self.dirs[1]):
            for r, _, fs in os.walk(root):
                out += [os.path.join(r, f) for f in fs if f.endswith(".json.gz")]
        return sorted(out, key=lambda p: os.path.getmtime(p), reverse=True)

    @staticmethod
    def read_backup(p):
        if p.endswith(".gz"):
            with gzip.open(p, "rb") as f:
                return json.loads(f.read().decode("utf-8"))
        return load_json(p)


def load_conf():
    try:
        c = load_json(CONF_PATH)
        return c if isinstance(c, dict) else {}
    except (OSError, ValueError):
        return {}


def save_conf(conf):
    write_atomic(CONF_PATH, json.dumps(conf, ensure_ascii=False, indent=1).encode("utf-8"), private=True)


# ================================================================ Health Planet（タニタ。公式 API v1）
class HealthPlanet:
    HOST = "https://www.healthplanet.jp"
    REDIRECT = HOST + "/success.html"       # 「クライアントアプリケーション」用。認証のあと、この画面にコードが出る
    TAGS = {"6021": "weight", "6022": "fat"}   # 筋肉量など（6023〜6029）は提供が終わっている

    class NeedLogin(Exception):
        pass

    def __init__(self, conf):
        self.c = conf      # client_id・client_secret・access・refresh・expires

    def ready(self):
        return bool(self.c.get("access"))

    def auth_url(self):
        return self.HOST + "/oauth/auth?" + urllib.parse.urlencode({
            "client_id": self.c["client_id"], "redirect_uri": self.REDIRECT, "scope": "innerscan",
            "response_type": "code"})

    @staticmethod
    def _open(url, data=None):
        req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode() if data else None,
                                     headers={"User-Agent": "Health_Navi"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8"))

    def _token(self, **kw):
        try:
            r = self._open(self.HOST + "/oauth/token", dict(
                client_id=self.c["client_id"], client_secret=self.c["client_secret"], redirect_uri=self.REDIRECT, **kw))
        except urllib.error.HTTPError as e:
            raise self.NeedLogin(f"Health Planet につなげませんでした（{e.code}）")
        except ValueError:
            raise self.NeedLogin("Health Planet の返事が読めませんでした")
        if not isinstance(r, dict) or not r.get("access_token"):
            raise self.NeedLogin("Health Planet の認証に失敗しました。コードを取り直してください")
        self.c["access"] = r["access_token"]
        self.c["refresh"] = r.get("refresh_token") or self.c.get("refresh")
        self.c["expires"] = time.time() + float(r.get("expires_in") or 86400 * 30)

    def connect(self, code):
        self._token(code=code.strip(), grant_type="authorization_code")

    def _refresh(self):
        if not self.c.get("refresh"):
            raise self.NeedLogin("Health Planet の認証の期限が切れました")
        self._token(refresh_token=self.c["refresh"], grant_type="refresh_token")

    def fetch(self, start, end, progress=lambda s: None):
        """[(測定日時, {項目: 値})]。1回に3か月までなので80日ずつ"""
        if (self.c.get("expires") or 0) < time.time() + 60:
            self._refresh()
        out, a, retried = [], start, False
        while a <= end:
            b = min(a + dt.timedelta(days=79), end)
            progress(f"Health Planet：{a:%Y/%m/%d}〜")
            q = {"access_token": self.c["access"], "date": "1", "from": f"{a:%Y%m%d}000000", "to": f"{b:%Y%m%d}235959",
                 "tag": ",".join(self.TAGS)}
            try:
                r = self._open(self.HOST + "/status/innerscan.json?" + urllib.parse.urlencode(q))
            except urllib.error.HTTPError as e:
                if e.code == 401 and not retried:
                    retried = True
                    self._refresh()
                    continue
                if e.code == 401:
                    raise self.NeedLogin("Health Planet の認証の期限が切れました")
                raise
            out += self.parse(r)
            a = b + dt.timedelta(days=1)
        return out

    @classmethod
    def parse(cls, r):
        rows = {}
        for x in (r.get("data") if isinstance(r, dict) else None) or []:
            k, t = cls.TAGS.get(str(x.get("tag"))), str(x.get("date") or "")
            if not k or not re.fullmatch(r"\d{12}(\d\d)?", t):
                continue
            try:
                v = float(x.get("keydata"))
            except (TypeError, ValueError):
                continue
            if BODY_RANGE[k][0] <= v <= BODY_RANGE[k][1]:
                rows.setdefault(f"{t[:4]}-{t[4:6]}-{t[6:8]}T{t[8:10]}:{t[10:12]}", {})[k] = v
        return sorted(rows.items())


# ================================================================ Garmin Connect（非公式ライブラリ garminconnect）
def _first(row, *names):
    """row か row['values'] から、最初に見つかった0以上の数"""
    v = row.get("values")
    for src in (row, v if isinstance(v, dict) else {}):
        for n in names:
            x = nz(src.get(n))
            if x is not None:
                return x
    return None


def _hours(sec):
    return None if sec is None else round(sec / 3600, 3)


def g_summary(r):
    return {"steps": _first(r, "totalSteps"), "rhr": pos(_first(r, "restingHeartRate")),
            "stress": pos(_first(r, "averageStressLevel")), "bb_high": pos(_first(r, "bodyBatteryHighestValue")),
            "bb_low": pos(_first(r, "bodyBatteryLowestValue")), "kcal": _first(r, "activeKilocalories"),
            "spo2": pos(_first(r, "averageSpo2"))}


def g_sleep_row(r):
    return {"sleep": _hours(pos(_first(r, "totalSleepTimeInSeconds", "sleepTimeSeconds"))),
            "deep": _hours(_first(r, "deepTime", "deepSleepSeconds")),
            "light": _hours(_first(r, "lightTime", "lightSleepSeconds")),
            "rem": _hours(_first(r, "remTime", "remSleepSeconds")),
            "awake": _hours(_first(r, "awakeTime", "awakeSleepSeconds")), "score": pos(_first(r, "sleepScore"))}


def g_sleep_day(r):
    d = (r or {}).get("dailySleepDTO") or {}
    if not pos(d.get("sleepTimeSeconds")):
        return {}
    o = g_sleep_row(d)
    o["score"] = pos((((d.get("sleepScores") or {}).get("overall")) or {}).get("value"))
    return o


def g_hrv(s):
    return {"hrv": pos(s.get("lastNightAvg"))}


def g_activity(a):
    t = a.get("startTimeLocal") or ""
    if not a.get("activityId") or not re.match(r"\d{4}-\d\d-\d\d", t):
        return None
    key = (a.get("activityType") or {}).get("typeKey") or ""
    return str(a["activityId"]), {
        "start": t[:16].replace(" ", "T"), "type": key, "name": a.get("activityName") or "",
        "min": None if num(a.get("duration")) is None else round(a["duration"] / 60, 1),
        "km": None if not pos(a.get("distance")) else round(a["distance"] / 1000, 2),
        "hr": pos(a.get("averageHR")), "kcal": pos(a.get("calories")),
        "load": None if nz(a.get("activityTrainingLoad")) is None else round(a["activityTrainingLoad"], 1)}


class GarminSource:
    class NeedLogin(Exception):
        pass

    def __init__(self, tokens=GARMIN_TOKENS):
        self.tokens = tokens
        self.g = None

    @staticmethod
    def lib():
        """使えなければ、その理由（文字）"""
        if sys.version_info < (3, 12):
            return f"Python 3.12 以上が必要です（この PC は {sys.version_info[0]}.{sys.version_info[1]}）"
        return None if importlib.util.find_spec("garminconnect") else "部品（garminconnect）が入っていません"

    def ready(self):
        return os.path.isdir(self.tokens) and bool(os.listdir(self.tokens))

    def login(self, email, password):
        """確認コードが要るときは、続きの情報を返す（resume に渡す）。済んだら None"""
        import garminconnect
        g = garminconnect.Garmin(email, password, return_on_mfa=True)
        st, state = g.login()
        if st == "needs_mfa":
            self._wait = g
            return state
        self._keep(g)
        return None

    def resume(self, state, code):
        self._wait.resume_login(state, code.strip())
        self._keep(self._wait)

    def _keep(self, g):
        os.makedirs(self.tokens, mode=0o700, exist_ok=True)
        g.client.dump(self.tokens)
        self.g = g

    def logout(self):
        self.g = None
        shutil.rmtree(self.tokens, ignore_errors=True)

    def _client(self):
        if self.g is None:
            import garminconnect
            if not self.ready():
                raise self.NeedLogin("Garmin にログインしていません")
            g = garminconnect.Garmin()
            try:
                g.login(self.tokens)
            except garminconnect.GarminConnectAuthenticationError:
                raise self.NeedLogin("Garmin のログインの期限が切れました。ログインし直してください")
            self.g = g
        return self.g

    def fetch(self, start, end, progress=lambda s: None):
        """({日付: 値}, {id: 運動}, [取れなかったもの])。1種類が取れなくても、ほかは続ける"""
        import garminconnect as gc
        g = self._client()
        days, acts, errs = {}, {}, []

        def put(d, vals):
            if isinstance(d, str) and re.match(r"\d{4}-\d\d-\d\d", d):
                days.setdefault(d[:10], {}).update({k: v for k, v in vals.items() if v is not None})

        def call(label, fn, *a, quiet=False):
            try:
                r = fn(*a)
                time.sleep(0.25)    # 続けて呼びすぎて止められないように
                return r
            except gc.GarminConnectTooManyRequestsError:
                raise
            except gc.GarminConnectAuthenticationError:
                self.g = None
                raise self.NeedLogin("Garmin のログインの期限が切れました。ログインし直してください")
            except Exception as e:
                if not quiet and label not in [x[0] for x in errs]:
                    errs.append((label, f"{type(e).__name__}: {e}"[:200]))
                return None

        def rows(x, *keys):
            if isinstance(x, dict):
                x = next((x[k] for k in keys if isinstance(x.get(k), list)), [])
            return [r for r in x or [] if isinstance(r, dict)]

        a = start
        try:
            while a <= end:
                b = min(a + dt.timedelta(days=27), end)
                s, e = iso(a), iso(b)
                progress(f"Garmin：{a:%Y/%m/%d}〜")
                for r in rows(call("歩数・心拍・ストレス", g.get_daily_summaries, s, e), "data"):
                    put(r.get("calendarDate"), g_summary(r))
                for r in rows(call("睡眠", g.get_sleep_daily, s, e)):
                    put(r.get("calendarDate"), g_sleep_row(r))
                for r in rows(call("心拍変動", g.get_hrv_data_range, s, e), "hrvSummaries"):
                    put(r.get("calendarDate"), g_hrv(r))
                best = {}   # 1日に何回か出る。いちばん早い（起きたとき）ものを使う
                for r in rows(call("トレーニングレディネス", g.get_training_readiness_range, s, e)):
                    k = (r.get("calendarDate"), str(r.get("timestampLocal") or r.get("timestamp") or ""))
                    if k[0] and pos(r.get("score")) and (k[0] not in best or k[1] < best[k[0]][0]):
                        best[k[0]] = (k[1], r["score"])
                for d, (_, v) in best.items():
                    put(d, {"readiness": v})
                for r in rows(call("VO2 Max", g.get_max_metrics_range, s, e)):
                    x = r.get("generic") or r.get("cycling") or {}
                    put(x.get("calendarDate"), {"vo2": pos(x.get("vo2MaxPreciseValue")) or pos(x.get("vo2MaxValue"))})
                for r in rows(call("運動", g.get_activities_by_date, s, e)):
                    x = g_activity(r)
                    if x:
                        acts[x[0]] = x[1]
                a = b + dt.timedelta(days=1)
            # まとめて取れなかった日は、新しい方から最大14日だけ1日ずつ取る（着けていない日は「データなし」が返るので失敗に数えない）
            for i in range(min(14, (end - start).days + 1)):
                d = iso(end - dt.timedelta(days=i))
                o = days.get(d, {})
                if "steps" not in o and "rhr" not in o:
                    put(d, g_summary(call("歩数・心拍・ストレス", g.get_user_summary, d, quiet=True) or {}))
                if "deep" not in o:
                    progress(f"Garmin：睡眠 {d}")
                    put(d, g_sleep_day(call("睡眠", g.get_sleep_data, d, quiet=True)))
                if "hrv" not in o:
                    put(d, g_hrv((call("心拍変動", g.get_hrv_data, d, quiet=True) or {}).get("hrvSummary") or {}))
        except gc.GarminConnectTooManyRequestsError:
            errs.append(("Garmin", "短い時間に何度も取り込んだため、Garmin に止められました。1時間ほど待ってください"))
        return days, acts, errs


# ================================================================ 表（CSV・コピーした表）の取り込み
def parse_number(s):
    s = unicodedata.normalize("NFKC", str(s)).replace(",", "").strip()
    m = re.match(r"[-+]?\d+(\.\d+)?", s)
    return float(m.group()) if m else None


def parse_date(s):
    """'YYYY-MM-DD' か None"""
    s = unicodedata.normalize("NFKC", str(s)).strip()
    m = re.search(r"(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})", s) or re.match(r"(\d{4})(\d\d)(\d\d)", s)
    if not m:
        return None
    try:
        return iso(dt.date(*map(int, m.groups())))
    except ValueError:
        return None


def parse_time(s):
    s = unicodedata.normalize("NFKC", str(s))
    m = re.search(r"(\d{1,2})\s*[:時]\s*(\d{1,2})", s)
    if m and int(m[1]) < 24 and int(m[2]) < 60:
        h = int(m[1])
        if re.search(r"午後|PM", s, re.I) and h < 12:
            h += 12
        elif re.search(r"午前|AM", s, re.I) and h == 12:
            h = 0
        return f"{h:02d}:{int(m[2]):02d}"
    return None


def header_key(h):
    h = unicodedata.normalize("NFKC", str(h)).replace(" ", "").lower()
    if re.search(r"スコア|判定|点数|目標|score", h):
        return None
    for key, pat in (("fat", r"体脂肪率|bodyfat"), ("visceral", r"内臓脂肪|visceral"), ("muscle", r"筋肉量|musclemass"),
                     ("bmr", r"基礎代謝|bmr"), ("bodyage", r"体内年齢|metabolicage"), ("bone", r"骨量|bonemass"),
                     ("water", r"体?水分率|bodywater"), ("weight", r"^体重|^weight"),
                     ("date", r"日付|測定日|日時|^date"), ("time", r"時刻|時間|^time")):
        if re.search(pat, h):
            return key
    return None


def parse_table(text):
    """見出しのある表を読む。([(日時, {項目: 値})], 読めた項目の名前)。形が違えば ValueError"""
    text = text.replace("\r\n", "\n").lstrip("\ufeff")
    delim = "\t" if "\t" in text else ","
    rows = [r for r in csv.reader(io.StringIO(text), delimiter=delim) if any(c.strip() for c in r)]
    for i, r in enumerate(rows):
        cols = {}
        for j, h in enumerate(r):
            k = header_key(h)
            if k and k not in cols.values():
                cols[j] = k
        if "date" in cols.values() and any(k in BODY_FIELDS for k in cols.values()):
            break
    else:
        raise ValueError("見出しの行（「日付」「体重」など）が見つかりません")
    out = []
    for r in rows[i + 1:]:
        o = {k: r[j] for j, k in cols.items() if j < len(r)}
        d = parse_date(o.get("date", ""))
        if not d:
            continue
        t = parse_time(o.get("time") or "") or parse_time(o["date"])
        vals = {}
        for k in BODY_FIELDS:
            v = parse_number(o[k]) if o.get(k, "").strip() else None
            if v is not None and BODY_RANGE[k][0] <= v <= BODY_RANGE[k][1]:
                vals[k] = v
        if vals:
            out.append((f"{d}T{t}" if t else d, vals))
    return out, [METRICS[k]["name"] for k in cols.values() if k in BODY_FIELDS]


def read_text(path):
    with open(path, "rb") as f:
        b = f.read()
    for enc in ("utf-8-sig", "cp932"):
        try:
            return b.decode(enc)
        except UnicodeDecodeError:
            pass
    raise ValueError("文字コードが読めません（UTF-8 か Shift-JIS にしてください）")


# ================================================================ 見本
def demo_doc(today=None, days=400):
    rnd = random.Random(7)
    today = today or dt.date.today()
    doc = new_doc()
    doc["settings"]["main"] = touch({"height": 170.0, "goal_weight": 64.0})
    fatigue = 0.0
    for i in range(days, -1, -1):
        d = today - dt.timedelta(days=i)
        s = iso(d)
        run = d.weekday() in (1, 3, 5) and rnd.random() < .85
        load = rnd.uniform(60, 170) * (1.4 if d.weekday() == 5 else 1) if run else 0
        ill = 24 <= i <= 27 or i == 0
        fatigue = fatigue * .6 + load / 170 + (1.6 if ill else 0)
        sl = max(4.2, min(9, rnd.gauss(6.9 + (.6 if d.weekday() > 4 else 0) - (1.3 if ill else 0), .6)))
        deep, rem = sl * rnd.uniform(.14, .22), sl * rnd.uniform(.18, .25)
        hrv = rnd.gauss(52 - fatigue * 5, 2.5)
        doc["garmin"][s] = touch(dict(
            steps=int(max(1500, rnd.gauss(8200 + (4500 if run else 0), 1700))) if i else 2140,
            rhr=round(rnd.gauss(49 + fatigue * 1.9, .9)), stress=round(rnd.gauss(28 + fatigue * 4, 3)),
            bb_high=round(max(30, min(100, rnd.gauss(88 - fatigue * 9, 5)))), bb_low=round(max(5, rnd.gauss(20, 5))),
            kcal=round(420 + load * 4), sleep=round(sl, 2), deep=round(deep, 2), rem=round(rem, 2),
            light=round(sl - deep - rem, 2), awake=round(rnd.uniform(.1, .6), 2),
            score=round(max(35, min(98, 78 + (sl - 7) * 11 - fatigue * 3 + rnd.gauss(0, 3)))), hrv=round(hrv),
            readiness=round(max(8, min(98, 80 - fatigue * 17 + rnd.gauss(0, 5)))), vo2=round(47 + (days - i) / days * 3, 1)))
        if run:
            doc["acts"][f"demo{i}"] = touch(dict(start=s + "T06:30", type="running", name="ランニング", min=round(load / 2.4),
                                                 km=round(load / 14, 1), hr=142, kcal=round(load * 4), load=round(load)))
        if rnd.random() < .93:
            w = 69.5 - 3.6 * (days - i) / days + math.sin(i / 21) * .5 + rnd.gauss(0, .3)
            f = 21.5 - 3 * (days - i) / days + rnd.gauss(0, .35)
            v = {"weight": round(w, 1), "fat": round(f, 1)}
            if d.weekday() == 6:
                v.update(muscle=round(w * (1 - f / 100) * .947, 1), visceral=round(9 - 1.5 * (days - i) / days, 1), bmr=round(w * 23.6))
            doc["body"][s + "T06:50"] = touch({"dt": s + "T06:50", "src": "見本", "v": v})
        if rnd.random() < .5:
            doc["memo"][s] = touch({"cond": 2 if ill else max(2, min(5, round(rnd.gauss(4 - fatigue * .5, .5)))),
                                    "text": "のどが少し痛い" if ill else ""})
    return doc


# ================================================================ 画面
C = dict(bg="#f3f4f6", card="#ffffff", line="#e3e5e8", ink="#191919", sub="#5f6368", band="#eceef1",
         tanita="#f47230", garmin="#257de0", self="#008a17", accent="#1757ac",
         deep="#1757ac", light="#84b9f3", rem="#6a4ce2", awake="#f2a600")
SRC_NAME = {"tanita": "タニタ体組成計", "garmin": "Garmin", "self": "自分の記録"}
STATE = {"bad": ("⚠ 注意", "#b3261e", "#fdecea"), "warn": ("⚠ やや注意", "#8a5300", "#fff4de"),
         "good": ("✓ いつもより良い", "#006c10", "#e8f6ea"), "usual": ("✓ いつもどおり", "#5f6368", "#ffffff"),
         "high": ("↑ いつもより高い", "#5f6368", "#ffffff"), "low": ("↓ いつもより低い", "#5f6368", "#ffffff"),
         None: ("", "#5f6368", "#ffffff")}
TILES = ("weight", "fat", "score", "hrv", "rhr", "bb_high", "stress", "readiness")
# (形, 項目, 題)。avg＝点と7日平均の線、line＝線、sparse＝たまにしか測らない項目の点と線、bar＝棒、range＝最低〜最高の棒、stack＝積み重ね
CARDS = (("avg", ("weight",), "体重"), ("avg", ("fat",), "体脂肪率"),
         ("sparse", ("muscle",), "筋肉量"), ("sparse", ("visceral",), "内臓脂肪レベル"),
         ("stack", ("deep", "light", "rem", "awake"), "睡眠時間"), ("line", ("score",), "睡眠スコア"),
         ("line", ("hrv",), "心拍変動（HRV）"), ("line", ("rhr",), "安静時心拍"),
         ("range", ("bb_low", "bb_high"), "ボディバッテリー（最低〜最高）"), ("line", ("stress",), "ストレス"),
         ("line", ("readiness",), "トレーニングレディネス"), ("bar", ("load",), "運動負荷"),
         ("bar", ("steps",), "歩数"), ("line", ("vo2",), "VO2 Max"), ("line", ("cond",), "体調（自分の記録）"))
RANGES = (("2週間", 14), ("1か月", 30), ("3か月", 90), ("半年", 182), ("1年", 365))
WD = "月火水木金土日"


def dlabel(d):
    return f"{d.month}/{d.day}（{WD[d.weekday()]}）"


def run_gui(demo=False):
    import tkinter as tk
    import tkinter.font as tkfont
    from tkinter import filedialog, messagebox, ttk

    class App:
        def __init__(self, root):
            self.root, self.demo = root, demo
            self.q = queue.Queue()
            self.conf = load_conf()
            self.hp = HealthPlanet(self.conf.setdefault("hp", {}))
            self.garmin = GarminSource()
            self.store, self.doc = None, None
            self.dirty, self.saving, self.busy = False, False, False
            self.today = dt.date.today()
            self.sel = self.today
            self.memo_day = None
            self._save_job = self._memo_job = self._draw_job = None
            self._fonts()
            if not self._open_data():
                root.destroy()
                return
            self.table = daily_table(self.doc)
            self._build()
            root.protocol("WM_DELETE_WINDOW", self.close)
            root.report_callback_exception = self._crash
            self.refresh()
            self.select_day(self.sel)
            root.after(100, self._poll)
            if not demo:
                if self.store.notice:
                    root.after(300, lambda: messagebox.showwarning("Health_Navi", self.store.notice))
                    self.mark()
                root.after(20000, self._watch)
                threading.Thread(target=self.store.backup, args=(copy.deepcopy(self.doc),), daemon=True).start()
                if self.conf.get("auto", True) and (self.hp.ready() or self.garmin.ready()):
                    root.after(800, self.sync)

        def _fonts(self):
            fams = set(tkfont.families())
            fam = next((f for f in ("Yu Gothic UI", "Meiryo UI", "Hiragino Sans", "Noto Sans CJK JP") if f in fams),
                       tkfont.nametofont("TkDefaultFont").actual("family"))
            for n in ("TkDefaultFont", "TkTextFont", "TkHeadingFont", "TkMenuFont"):
                tkfont.nametofont(n).configure(family=fam, size=10)
            self.f = tkfont.nametofont("TkDefaultFont")
            self.fs = tkfont.Font(family=fam, size=9)
            self.fb = tkfont.Font(family=fam, size=11, weight="bold")
            self.fl = tkfont.Font(family=fam, size=18, weight="bold")

        def _crash(self, *exc):
            import traceback
            traceback.print_exception(*exc)
            self.say(f"エラーが起きました：{exc[1]}")

        # ------------------------------------------------ データファイル
        def _open_data(self):
            if self.demo:
                self.doc = demo_doc()
                return True
            path = self.conf.get("path")
            while True:
                if not path:
                    path = self._ask_folder()
                    if not path:
                        return False
                if not os.path.isdir(os.path.dirname(path)):
                    # 空のデータで始めない（Google ドライブがまだつながっていないだけのことがある）
                    if messagebox.askretrycancel("Health_Navi", "データフォルダが見つかりません。\n" + os.path.dirname(path) +
                                                 "\n\nGoogle ドライブが起動しているか確かめて［再試行］を押してください。"
                                                 "\n［キャンセル］で、別のフォルダを選べます。"):
                        continue
                    path = None
                    continue
                try:
                    self.store = Store(path)
                    self.doc = self.store.load()
                except (OSError, ValueError) as e:
                    messagebox.showerror("Health_Navi", f"データを開けませんでした。ファイルは変えていません。\n{e}")
                    return False
                if self.conf.get("path") != path:
                    self.conf["path"] = path
                    save_conf(self.conf)
                return True

        def _ask_folder(self):
            messagebox.showinfo("Health_Navi", "データを保存するフォルダを選んでください。\n"
                                "Google ドライブの中のフォルダにすると、ほかの PC でも同じデータが見られます。")
            d = filedialog.askdirectory(title="データを保存するフォルダ")
            return os.path.join(os.path.abspath(d), DATA_NAME) if d else None

        def change_folder(self):
            if self.demo or self.busy:
                return
            d = filedialog.askdirectory(title="データを保存するフォルダ", initialdir=os.path.dirname(self.store.path))
            if not d:
                return
            path = os.path.join(os.path.abspath(d), DATA_NAME)
            if path == self.store.path or not self.save_now():
                return
            try:
                st = Store(path)
                if os.path.exists(path):    # すでにあるデータとまとめる（どちらも消さない）
                    self.doc = merge_doc(None, self.doc, st.load())
                self.store = st
                self.doc = st.save(self.doc)
            except (OSError, ValueError) as e:
                messagebox.showerror("Health_Navi", f"移せませんでした。元のフォルダのまま使います。\n{e}")
                self._reopen()
                return
            self.conf["path"] = path
            save_conf(self.conf)
            self.refresh()
            self.path_lbl.config(text=path)
            self.say("保存先を変えました（元のファイルも残してあります）")

        def _reopen(self):
            self.store = Store(self.conf["path"])
            self.doc = self.store.load()
            self.refresh()

        def mark(self):
            """変えたら呼ぶ。少し後で保存する"""
            self.dirty = True
            if self.demo:
                return
            if self._save_job:
                self.root.after_cancel(self._save_job)
            self._save_job = self.root.after(1200, self._save_bg)

        def _save_bg(self):
            self._save_job = None
            if self.saving or not self.dirty:
                if self.dirty:
                    self._save_job = self.root.after(500, self._save_bg)
                return
            self.saving, self.dirty = True, False
            snap = copy.deepcopy(self.doc)

            def work():
                try:
                    self.q.put(("saved", snap, self.store.save(snap)))
                except Exception as e:
                    self.q.put(("savefail", e))
            threading.Thread(target=work, daemon=True).start()

        def _saved(self, snap, out):
            self.saving = False
            if out != snap:     # ほかの PC の変更が入った
                self.doc = merge_doc(snap, self.doc, copy.deepcopy(out))
                self.refresh()
                self.load_memo()
            if not self.busy and "⚠" not in self.msg.cget("text"):
                self.say("保存しました " + time.strftime("%H:%M"))

        def save_now(self):
            """その場で保存。できなければ False"""
            if self.demo:
                return True
            self.flush_memo()
            self.grid.commit()
            try:
                if self.dirty or self.saving:
                    self.doc = copy.deepcopy(self.store.save(self.doc))
                    self.dirty = False
                return True
            except Exception as e:
                self.dirty = True
                messagebox.showerror("Health_Navi", f"保存できませんでした。\n{e}")
                return False

        def _watch(self):
            """ほかの PC の変更を取り込む"""
            self.root.after(20000, self._watch)
            if dt.date.today() != self.today:
                self.today = dt.date.today()
                self.refresh()
            if not self.saving and not self.dirty and not self.grid.ed and self.store.changed_outside():
                self.dirty = True
                self._save_bg()

        def close(self):
            if not self.save_now() and not messagebox.askyesno("Health_Navi", "保存できていません。それでも閉じますか？"):
                return
            self.root.destroy()

        # ------------------------------------------------ 画面の組み立て
        def _build(self):
            r = self.root
            r.title("Health_Navi" + ("（見本。保存しません）" if self.demo else ""))
            r.geometry("1320x860")
            r.minsize(900, 560)
            r.configure(bg=C["bg"])
            st = ttk.Style()
            if sys.platform.startswith("linux"):
                st.theme_use("clam")
            st.configure("Treeview", rowheight=int(self.f.metrics("linespace") * 1.5))
            top = tk.Frame(r, bg=C["bg"])
            top.pack(fill="x", padx=10, pady=(8, 2))
            self.sync_btn = ttk.Button(top, text="⟳ 今すぐ更新（F5）", command=self.sync)
            self.sync_btn.pack(side="left")
            self.msg = tk.Label(top, bg=C["bg"], fg=C["sub"], anchor="w")
            self.msg.pack(side="left", padx=10, fill="x", expand=True)
            self.nb = ttk.Notebook(r)
            self.nb.pack(fill="both", expand=True, padx=8, pady=(2, 8))
            self._build_dash()
            self._build_compare()
            self.tab_grid = ttk.Frame(self.nb)
            self.nb.add(self.tab_grid, text="  体組成の記録  ")
            self.grid = BodyGrid(self, self.tab_grid)
            self._build_setup()
            self.nb.bind("<<NotebookTabChanged>>", self._tab)
            r.bind("<F5>", lambda e: self.sync())
            r.bind("<Control-s>", lambda e: self.save_now() and self.say("保存しました"))
            if not self.demo and not (self.hp.ready() or self.garmin.ready()) and not self.doc["body"] and not self.doc["garmin"]:
                self.nb.select(self.tab_setup)
                self.say("はじめに、この画面で Garmin と Health Planet をつないでください")

        def _tab(self, _=None):
            self.grid.leave()
            cur = self.nb.select()
            if cur == str(self.tab_cmp):
                self.draw_compare()
            elif cur == str(self.tab_grid):
                self.grid.shown()

        def say(self, s):
            self.msg.config(text=s)

        def refresh(self):
            """データが変わったあとの描き直し"""
            self.table = daily_table(self.doc)
            self.draw()
            self.fill_day()
            self.grid.reload()
            if self.nb.select() == str(self.tab_cmp):
                self.draw_compare()

        # ------------------------------------------------ ダッシュボード
        def _build_dash(self):
            tab = tk.Frame(self.nb, bg=C["bg"])
            self.nb.add(tab, text="  ダッシュボード  ")
            side = tk.Frame(tab, bg=C["card"], width=310)
            side.pack(side="right", fill="y")
            side.pack_propagate(False)
            left = tk.Frame(tab, bg=C["bg"])
            left.pack(side="left", fill="both", expand=True)
            bar = tk.Frame(left, bg=C["bg"])
            bar.pack(fill="x", padx=10, pady=(6, 0))
            self.span = tk.IntVar(value=self.conf.get("span", 90))
            for name, n in RANGES:
                tk.Radiobutton(bar, text=name, value=n, variable=self.span, indicatoron=False, padx=10, pady=2, bd=1,
                               bg="#ffffff", selectcolor="#cce3fd", command=self._span).pack(side="left", padx=(0, 2))
            for k in ("tanita", "garmin", "self"):
                tk.Label(bar, text="●", fg=C[k], bg=C["bg"]).pack(side="left", padx=(12, 0))
                tk.Label(bar, text=SRC_NAME[k], fg=C["sub"], bg=C["bg"], font=self.fs).pack(side="left")
            tk.Label(bar, text="■", fg="#d5d9de", bg=C["bg"]).pack(side="left", padx=(12, 0))
            tk.Label(bar, text="いつもの範囲（直近28日の平均±標準偏差）", fg=C["sub"], bg=C["bg"], font=self.fs).pack(side="left")
            wrap = tk.Frame(left, bg=C["bg"])
            wrap.pack(fill="both", expand=True)
            self.cv = tk.Canvas(wrap, bg=C["bg"], highlightthickness=0)
            sb = ttk.Scrollbar(wrap, orient="vertical", command=self.cv.yview)
            self.cv.configure(yscrollcommand=sb.set)
            sb.pack(side="right", fill="y")
            self.cv.pack(side="left", fill="both", expand=True)
            self.cv.bind("<Configure>", self._cv_size)
            self.cv.bind("<Motion>", self._hover)
            self.cv.bind("<Leave>", lambda e: self._cross(None))
            self.cv.bind("<Button-1>", self._click)
            for w in (self.cv,):
                w.bind("<MouseWheel>", lambda e: self.cv.yview_scroll(int(-e.delta / 40) or (-1 if e.delta > 0 else 1), "units"))
                w.bind("<Button-4>", lambda e: self.cv.yview_scroll(-3, "units"))
                w.bind("<Button-5>", lambda e: self.cv.yview_scroll(3, "units"))
            self.cv.configure(yscrollincrement=20)
            self.plots, self._w = [], 0
            self._build_day(side)

        def _span(self):
            self.conf["span"] = self.span.get()
            if not self.demo:
                save_conf(self.conf)
            self.draw()

        def _cv_size(self, e):
            if abs(e.width - self._w) < 3:
                return
            if self._draw_job:
                self.root.after_cancel(self._draw_job)
            self._draw_job = self.root.after(60, self.draw)

        def _box(self, x, y, w, h, fill="#ffffff", outline=None):
            self.cv.create_rectangle(x, y, x + w, y + h, fill=fill, outline=outline or C["line"])

        def draw(self):
            self._draw_job = None
            cv = self.cv
            w = cv.winfo_width()
            if w < 50:
                return
            self._w = w
            cv.delete("all")
            self.plots = []
            pad = 10
            y = self._summary(pad, 8, w - 2 * pad)
            y = self._tiles(pad, y + 8, w - 2 * pad)
            end = self.today
            start = end - dt.timedelta(days=self.span.get() - 1)
            weekly = self.span.get() > 120
            have = {k for r in self.table.values() for k in r}
            cards = [c for c in CARDS if any(k in have for k in c[1])]
            cols = 2 if w > 760 else 1
            cw, ch = (w - pad * (cols + 1)) / cols, 178
            y += 10
            for i, (kind, keys, title) in enumerate(cards):
                self._card(pad + (i % cols) * (cw + pad), y + (i // cols) * (ch + pad), cw, ch, kind, keys, title, start, end, weekly)
            rows = math.ceil(len(cards) / cols)
            if not cards:
                cv.create_text(w / 2, y + 60, text="まだ記録がありません。「取り込み・設定」でつなぐか、「体組成の記録」に入力してください。", fill=C["sub"], font=self.f)
            cv.configure(scrollregion=(0, 0, w, y + max(rows, 1) * (ch + pad) + 10))
            self._mark_sel()

        def _summary(self, x, y, w):
            """いつもと違う項目のまとめ"""
            bad, good, known = [], [], 0
            for k, m in METRICS.items():
                if m["good"] == 0 or k in ("cond", "bb_low", "vo2"):
                    continue
                d = latest_day(self.table, k, self.today)
                s = judge(self.table, k, d)[0] if d else None
                known += s is not None
                (bad if s in ("bad", "warn") else good if s == "good" else []).append(m["name"])
            if not known:
                text, col, bg = "「いつも」と比べるには、7日分以上の記録が必要です。", C["sub"], "#ffffff"
            elif bad:
                text, col, bg = "⚠ いつもより良くない：" + "・".join(bad), STATE["warn"][1], STATE["warn"][2]
                if good:
                    text += "\n✓ いつもより良い：" + "・".join(good)
            else:
                text, col, bg = "✓ 注意する項目はありません。" + ("いつもより良い：" + "・".join(good) if good else ""), STATE["good"][1], STATE["good"][2]
            t = self.cv.create_text(x + 12, y + 8, text=text, anchor="nw", width=w - 24, font=self.fb, fill=col)
            h = self.cv.bbox(t)[3] - y + 8
            self._box(x, y, w, h, bg, bg if bg != "#ffffff" else None)
            self.cv.tag_raise(t)
            return y + h

        def _tiles(self, x, y, w):
            keys = [k for k in TILES if any(k in r for r in self.table.values())]
            if not keys:
                return y
            cols = min(len(keys), 8 if w > 1250 else 4 if w > 560 else 2)
            g = 8
            tw, th = (w - g * (cols - 1)) / cols, 92
            for i, k in enumerate(keys):
                m = METRICS[k]
                tx, ty = x + (i % cols) * (tw + g), y + (i // cols) * (th + g)
                d = latest_day(self.table, k, self.today, back=14 if m["src"] == "tanita" else 3)
                s, diff = judge(self.table, k, d) if d else (None, None)
                txt, col, bg = STATE[s]
                self._box(tx, ty, tw, th, bg)
                cv = self.cv
                cv.create_oval(tx + 10, ty + 12, tx + 18, ty + 20, fill=C[m["src"]], outline="")
                when = "" if not d or d == self.today else "きのう" if (self.today - d).days == 1 else dlabel(d)
                wt = cv.create_text(tx + tw - 8, ty + 16, text=when, anchor="e", font=self.fs, fill=C["sub"])
                name = m["name"].replace("トレーニングレディネス", "レディネス").replace("心拍変動（HRV）", "心拍変動")
                room = (cv.bbox(wt) or (tx + tw,))[0] - tx - 26
                while len(name) > 2 and self.f.measure(name) > room:
                    name = name[:-2] + "…"
                cv.create_text(tx + 24, ty + 16, text=name, anchor="w", font=self.f, fill=C["sub"])
                v = self.table[iso(d)][k] if d else None
                cv.create_text(tx + 10, ty + 42, text=fmt(k, v), anchor="w", font=self.fl, fill=C["ink"])
                line = txt
                if diff is not None:
                    line += f"（{diff:+.{m['dec']}f}）"
                elif v is not None:
                    line = "比べる記録が足りません"
                goal = num((self.doc["settings"].get("main") or {}).get("goal_weight"))
                if k == "weight" and goal and v is not None:
                    line = (f"いつもより {diff:+.1f}・" if diff is not None else "") + (
                        f"目標まで {goal - v:+.1f} kg" if abs(v - goal) >= .05 else "目標どおり")
                while len(line) > 4 and self.fs.measure(line) > tw - 18:
                    line = line[:-2] + "…"
                cv.create_text(tx + 10, ty + 74, text=line, anchor="w", font=self.fs, fill=col)
            return y + math.ceil(len(keys) / cols) * (th + g) - g

        def _card(self, x, y, w, h, kind, keys, title, start, end, weekly):
            cv = self.cv
            m = METRICS.get(keys[-1]) or METRICS["sleep"]
            color = C[m["src"]]
            self._box(x, y, w, h)
            data = series(self.table, keys, start, end, weekly)
            cv.create_oval(x + 12, y + 13, x + 20, y + 21, fill=color, outline="")
            cv.create_text(x + 26, y + 17, text=title + (("　週合計" if keys[0] in WEEK_SUM else "　週平均") if weekly else ""), anchor="w", font=self.f, fill=C["ink"])
            val = cv.create_text(x + w - 12, y + 17, anchor="e", font=self.f, fill=C["ink"])
            L, R, T, B = x + 46, x + w - 14, y + 34, y + h - 24
            if kind == "stack":
                lx = L
                for k, n in SLEEP_PARTS:
                    cv.create_rectangle(lx, y + 32, lx + 9, y + 41, fill=C[k], outline="")
                    t = cv.create_text(lx + 13, y + 37, text=n, anchor="w", font=self.fs, fill=C["sub"])
                    lx = cv.bbox(t)[2] + 10
                T += 14
            avg = {}
            if kind == "avg":
                step = 7 if weekly else 1
                avg = {d: moving_avg(self.table, keys[0], min(d + dt.timedelta(days=step - 1), end)) for d, _ in data}
            vals = [v for _, o in data for v in o.values() if v is not None]
            plot = dict(x0=L, x1=R, y0=T, y1=B, top=y, bottom=y + h, kind=kind, keys=keys, data=data, val=val, weekly=weekly, avg=avg)
            n = len(data)
            slot = (R - L) / n
            X = plot["X"] = lambda i: L + slot * (i + .5)
            if not vals:
                cv.create_text((L + R) / 2, (T + B) / 2, text="この期間の記録はありません", font=self.fs, fill=C["sub"])
                self.plots.append(plot)
                self._value(plot, None)
                return
            goal = num((self.doc["settings"].get("main") or {}).get("goal_weight")) if keys[0] == "weight" else None
            band = baseline(self.table, keys[0], end + dt.timedelta(days=1)) if kind == "line" and not weekly and keys[0] not in ("vo2", "cond") else None
            if kind == "stack":
                lo, hi = 0, max(sum(v or 0 for v in o.values()) for _, o in data) * 1.05
            elif kind == "bar":
                lo, hi = 0, max(vals) * 1.05 or 1
            elif kind == "range":
                lo, hi = 0, 100
            elif keys[0] == "cond":
                lo, hi = .7, 5.3
            else:
                ex = vals + ([goal] if goal else []) + ([band[0] - band[1], band[0] + band[1]] if band else [])
                lo, hi = min(ex), max(ex)
                gap = max((hi - lo) * .1, m["sd"])
                lo, hi = lo - gap, hi + gap
            Y = lambda v: B - (v - lo) / (hi - lo) * (B - T)
            if band:
                cv.create_rectangle(L, Y(band[0] + band[1]), R, Y(band[0] - band[1]), fill=C["band"], outline="")
            ticks = [1, 3, 5] if keys[0] == "cond" else nice_ticks(lo, hi)
            dec = 0 if all(abs(t - round(t)) < 1e-6 for t in ticks) else 1
            for t in ticks:
                cv.create_line(L, Y(t), R, Y(t), fill=C["line"])
                s = {1: "悪い", 3: "ふつう", 5: "良い"}[t] if keys[0] == "cond" else f"{t:,.{dec}f}"
                cv.create_text(L - 5, Y(t), text=s, anchor="e", font=self.fs, fill=C["sub"])
            self._xaxis(data, X, B, weekly)
            if goal:
                cv.create_line(L, Y(goal), R, Y(goal), fill=C["sub"], dash=(4, 3))
                cv.create_text(R, Y(goal) - 8, text=f"目標 {goal:.1f}", anchor="e", font=self.fs, fill=C["sub"])
            bw = max(1, min(18, slot - (2 if slot > 5 else 0)))
            if kind == "avg":
                for i, (d, o) in enumerate(data):
                    if o[keys[0]] is not None and not weekly:
                        cv.create_oval(X(i) - 2, Y(o[keys[0]]) - 2, X(i) + 2, Y(o[keys[0]]) + 2, fill="#f9c0a1", outline="")
                src = [(i, o[keys[0]] if weekly else avg[d]) for i, (d, o) in enumerate(data)]
                self._line(src, X, Y, color, 1)
            elif kind == "line":
                self._line([(i, o[keys[0]]) for i, (_, o) in enumerate(data)], X, Y, color, 1 if weekly else 3)
            elif kind == "sparse":
                self._line([(i, o[keys[0]]) for i, (_, o) in enumerate(data)], X, Y, color, 7 if weekly else 45)
                for i, (_, o) in enumerate(data):
                    if o[keys[0]] is not None and not weekly:
                        cv.create_oval(X(i) - 3, Y(o[keys[0]]) - 3, X(i) + 3, Y(o[keys[0]]) + 3, fill=color, outline=C["card"])
            elif kind == "bar":
                for i, (_, o) in enumerate(data):
                    if o[keys[0]]:
                        cv.create_rectangle(X(i) - bw / 2, Y(o[keys[0]]), X(i) + bw / 2, B, fill=color, outline="")
            elif kind == "range":
                for i, (_, o) in enumerate(data):
                    if None not in o.values():
                        cv.create_rectangle(X(i) - bw / 2, Y(o["bb_high"]), X(i) + bw / 2, Y(o["bb_low"]), fill=color, outline="")
            elif kind == "stack":
                for i, (_, o) in enumerate(data):
                    base = 0
                    for k, _n in SLEEP_PARTS:
                        if o[k]:
                            top = base + o[k]
                            gap = 1 if Y(base) - Y(top) > 3 and base else 0
                            cv.create_rectangle(X(i) - bw / 2, Y(top), X(i) + bw / 2, Y(base) - gap, fill=C[k], outline="")
                            base = top
            self.plots.append(plot)
            self._value(plot, None)

        def _line(self, pts, X, Y, color, maxgap):
            """maxgap 日より長く空いたら線を切る"""
            seg, last = [], None
            for i, v in pts + [(10 ** 9, 0)]:
                if v is None:
                    continue
                if last is not None and i - last > maxgap:
                    if len(seg) >= 4:
                        self.cv.create_line(*seg, fill=color, width=2, capstyle="round", joinstyle="round")
                    elif seg:
                        self.cv.create_oval(seg[0] - 3, seg[1] - 3, seg[0] + 3, seg[1] + 3, fill=color, outline="")
                    seg = []
                if i < 10 ** 9:
                    seg += [X(i), Y(v)]
                    last = i

        def _xaxis(self, data, X, B, weekly):
            last = -999
            for i, (d, _) in enumerate(data):
                if len(data) <= 16:
                    ok, s = True, f"{d.month}/{d.day}"
                elif not weekly:
                    ok, s = (d.weekday() == 0), f"{d.month}/{d.day}"
                else:
                    ok, s = d.day <= 7, f"{d.month}月" if d.month > 1 else f"{d.year}年"
                if ok and X(i) - last > 44:
                    self.cv.create_text(X(i), B + 11, text=s, font=self.fs, fill=C["sub"])
                    last = X(i)

        def _value(self, p, i):
            """カードの右上に、指している日（無ければ最新）の値を出す"""
            data = p["data"]
            if i is None:
                i = next((j for j in range(len(data) - 1, -1, -1) if any(v is not None for v in data[j][1].values())), None)
            if i is None:
                self.cv.itemconfigure(p["val"], text="")
                return
            d, o = data[i]
            k = p["keys"]
            if p["kind"] == "stack":
                parts = [o[x] for x in ("deep", "light", "rem") if o[x] is not None]
                s = fmt("sleep", sum(parts)) if parts else "―"
            elif p["kind"] == "range":
                s = "―" if None in o.values() else f"{o['bb_low']:.0f}〜{o['bb_high']:.0f}"
            else:
                s = fmt(k[0], o[k[0]])
            if p["kind"] == "avg" and not p["weekly"] and p["avg"].get(d) is not None:
                s += f"（7日平均 {fmt(k[0], p['avg'][d], False)}）"
            self.cv.itemconfigure(p["val"], text=(f"{d.month}/{d.day}の週" if p["weekly"] else dlabel(d)) + "　" + s)

        def _index(self, e):
            x, y = self.cv.canvasx(e.x), self.cv.canvasy(e.y)
            for p in self.plots:
                if p["x0"] <= x <= p["x1"] and p["top"] <= y <= p["bottom"]:
                    n = len(p["data"])
                    return min(n - 1, int((x - p["x0"]) / (p["x1"] - p["x0"]) * n))
            return None

        def _hover(self, e):
            self._cross(self._index(e))

        def _cross(self, i):
            """全部のグラフの同じ日に縦線を引く"""
            if i == getattr(self, "_ci", None):
                return
            self._ci = i
            self.cv.delete("cross")
            for p in self.plots:
                self._value(p, i)
                if i is not None:
                    self.cv.create_line(p["X"](i), p["y0"], p["X"](i), p["y1"], fill=C["ink"], tags="cross")

        def _click(self, e):
            self.cv.focus_set()
            i = self._index(e)
            if i is not None:
                d = self.plots[0]["data"][i][0]
                self.select_day(min(d, self.today))

        def _mark_sel(self):
            self.cv.delete("sel")
            self._ci = None
            for p in self.plots:
                for i, (d, _) in enumerate(p["data"]):
                    if d == self.sel or (p["weekly"] and d <= self.sel < d + dt.timedelta(days=7)):
                        x = p["X"](i)
                        self.cv.create_polygon(x - 5, p["y1"] + 7, x + 5, p["y1"] + 7, x, p["y1"] + 1, fill=C["ink"], tags="sel")

        # ------------------------------------------------ 右側：選んだ日
        def _build_day(self, side):
            head = tk.Frame(side, bg=C["card"])
            head.pack(fill="x", padx=8, pady=(8, 4))
            ttk.Button(head, text="◀", width=3, command=lambda: self.select_day(self.sel - dt.timedelta(days=1))).pack(side="left")
            self.day_lbl = tk.Label(head, bg=C["card"], font=self.fb)
            self.day_lbl.pack(side="left", expand=True)
            ttk.Button(head, text="今日", width=5, command=lambda: self.select_day(self.today)).pack(side="right")
            self.next_btn = ttk.Button(head, text="▶", width=3, command=lambda: self.select_day(self.sel + dt.timedelta(days=1)))
            self.next_btn.pack(side="right")
            box = tk.Frame(side, bg=C["card"])
            box.pack(side="bottom", fill="x", padx=10, pady=8)
            tk.Label(box, text="体調", bg=C["card"], anchor="w", font=self.fb).pack(fill="x")
            self.cond = tk.IntVar(value=0)
            row = tk.Frame(box, bg=C["card"])
            row.pack(fill="x", pady=(2, 6))
            for i, v in enumerate((5, 4, 3, 2, 1)):
                b = tk.Radiobutton(row, text=COND[v], value=v, variable=self.cond, indicatoron=False, bd=1, pady=3, font=self.fs,
                                   bg="#ffffff", selectcolor="#cfeed4")
                b.grid(row=0, column=i, sticky="ew", padx=1)
                b.bind("<ButtonRelease-1>", lambda e, v=v: self.root.after_idle(self._cond, v))
                row.columnconfigure(i, weight=1)
            tk.Label(box, text="メモ", bg=C["card"], anchor="w", font=self.fb).pack(fill="x")
            self.memo = tk.Text(box, height=5, width=10, wrap="word", font=self.f, relief="solid", bd=1, undo=True)
            self.memo.pack(fill="x", pady=(2, 0))
            self.memo.bind("<KeyRelease>", self._memo_key)
            self.memo.bind("<FocusOut>", lambda e: self.flush_memo())
            self.day_txt = tk.Text(side, bg=C["card"], bd=0, highlightthickness=0, wrap="none", font=self.f, cursor="arrow",
                                   state="disabled", width=10, padx=10, spacing1=2, tabs=(150, 225))
            self.day_txt.pack(fill="both", expand=True)
            for s, (_, col, _bg) in STATE.items():
                self.day_txt.tag_configure(str(s), foreground=col, font=self.fs)
            self.day_txt.tag_configure("h", font=self.fb, spacing1=8)
            self.day_txt.tag_configure("sub", foreground=C["sub"], font=self.fs, wrap="word")

        def select_day(self, d):
            if d > self.today:
                return
            self.flush_memo()
            self.sel = d
            self.fill_day()
            self.load_memo()
            self._mark_sel()

        def fill_day(self):
            d, t = self.sel, self.day_txt
            self.day_lbl.config(text=f"{d.year}年 {dlabel(d)}")
            self.next_btn.state(["disabled" if d >= self.today else "!disabled"])
            row = self.table.get(iso(d), {})
            y0 = t.yview()[0]
            t.config(state="normal")
            t.delete("1.0", "end")
            for src in ("tanita", "garmin"):
                keys = [k for k, m in METRICS.items() if m["src"] == src and row.get(k) is not None]
                t.insert("end", SRC_NAME[src] + "\n", "h")
                if not keys:
                    t.insert("end", "この日の記録はありません\n", "sub")
                for k in keys:
                    unfinished = METRICS[k].get("partial") and d == self.today
                    s, diff = (None, None) if unfinished else judge(self.table, k, d)
                    t.insert("end", f"{METRICS[k]['name'].replace('トレーニング', '')}\t{fmt(k, row[k])}\t")
                    if unfinished:
                        t.insert("end", "途中", "sub")
                    elif s:
                        mark = {"bad": "⚠", "warn": "⚠", "good": "✓", "high": "↑", "low": "↓", "usual": ""}[s]
                        t.insert("end", f"{mark}{diff:+.{METRICS[k]['dec']}f}", s)
                    t.insert("end", "\n")
            acts = sorted((a for a in self.doc["acts"].values() if not a.get("del") and (a.get("start") or "")[:10] == iso(d)),
                          key=lambda a: a["start"])
            if acts:
                t.insert("end", "運動\n", "h")
            for a in acts:
                s = f"{a['start'][11:16]}　{ACT_NAMES.get(a.get('type'), a.get('name') or a.get('type') or '運動')}"
                s2 = [f"{a['min']:.0f}分" if a.get("min") else "", f"{a['km']:.1f}km" if a.get("km") else "",
                      f"心拍 {a['hr']:.0f}" if a.get("hr") else "", f"負荷 {a['load']:.0f}" if a.get("load") else ""]
                t.insert("end", s + "\n")
                t.insert("end", "　" + "　".join(x for x in s2 if x) + "\n", "sub")
            t.insert("end", "\n右の数字は、いつも（前28日の平均）との差\n", "sub")
            t.config(state="disabled")
            t.yview_moveto(y0)

        def load_memo(self):
            r = self.doc["memo"].get(iso(self.sel)) or {}
            self.cond.set(int(num(r.get("cond")) or 0))
            text = r.get("text") or ""
            if self.memo_day != self.sel or self.memo.get("1.0", "end-1c") != text:
                self.memo.delete("1.0", "end")
                self.memo.insert("1.0", text)
                self.memo.edit_reset()
            self.memo_day = self.sel

        def _cond(self, v):
            k = iso(self.sel)
            old = num((self.doc["memo"].get(k) or {}).get("cond"))
            v = 0 if old == v else v        # 同じものをもう一度押すと外れる
            self.cond.set(v)
            touch(self.doc["memo"].setdefault(k, {}))["cond"] = v
            self.mark()
            self.table = daily_table(self.doc)
            self.draw()

        def _memo_key(self, _):
            if self._memo_job:
                self.root.after_cancel(self._memo_job)
            self._memo_job = self.root.after(1500, self.flush_memo)

        def flush_memo(self):
            if self._memo_job:
                self.root.after_cancel(self._memo_job)
                self._memo_job = None
            if self.memo_day is None:
                return
            k, text = iso(self.memo_day), self.memo.get("1.0", "end-1c")
            if text != ((self.doc["memo"].get(k) or {}).get("text") or ""):
                touch(self.doc["memo"].setdefault(k, {}))["text"] = text
                self.mark()

        # ------------------------------------------------ 比べる
        def _build_compare(self):
            tab = self.tab_cmp = tk.Frame(self.nb, bg=C["bg"])
            self.nb.add(tab, text="  比べる  ")
            bar = tk.Frame(tab, bg=C["bg"])
            bar.pack(fill="x", padx=10, pady=8)
            self.names = {m["name"]: k for k, m in METRICS.items()}
            names = list(self.names)
            self.cx, self.cy = tk.StringVar(value=METRICS["load"]["name"]), tk.StringVar(value=METRICS["hrv"]["name"])
            self.lag = tk.StringVar(value="次の日")
            for lab, var, vals, w in (("ある日の", self.cx, names, 22), ("と、", self.lag, ("同じ日", "次の日"), 7), ("の", self.cy, names, 22)):
                tk.Label(bar, text=lab, bg=C["bg"]).pack(side="left", padx=4)
                c = ttk.Combobox(bar, textvariable=var, values=vals, state="readonly", width=w)
                c.pack(side="left")
                c.bind("<<ComboboxSelected>>", lambda e: self.draw_compare())
            tk.Label(bar, text="の関係（直近1年）", bg=C["bg"]).pack(side="left", padx=4)
            self.cc = tk.Canvas(tab, bg=C["card"], highlightthickness=0)
            self.cc.pack(fill="both", expand=True, padx=10, pady=(0, 10))
            self.cc.bind("<Configure>", lambda e: self.draw_compare())

        def draw_compare(self):
            cv = self.cc
            cv.delete("all")
            W, H = cv.winfo_width(), cv.winfo_height()
            if W < 100:
                return
            kx, ky, lag = self.names[self.cx.get()], self.names[self.cy.get()], int(self.lag.get() == "次の日")
            pts = []
            for i in range(1, 366):     # 今日は途中なので使わない
                d = self.today - dt.timedelta(days=i)
                a = self.table.get(iso(d), {}).get(kx)
                b = self.table.get(iso(d + dt.timedelta(days=lag)), {}).get(ky)
                if lag and i == 1 and METRICS[ky].get("partial"):
                    b = None
                if a is not None and b is not None:
                    pts.append((a, b, d))
            r = pearson(pts)
            if len(pts) < 10 or r is None:
                cv.create_text(W / 2, H / 2, text=f"比べるには記録が足りません（{len(pts)}日分。10日分以上で表示します）", font=self.f, fill=C["sub"])
                return
            a = abs(r)
            word = "はっきりした関係は見られません" if a < .2 else (
                ("弱い" if a < .4 else "中くらいの" if a < .7 else "強い") + "関係：" + METRICS[kx]["name"] + "が高い日は、"
                + self.lag.get() + "の" + METRICS[ky]["name"] + ("も高い" if r > 0 else "が低い") + "傾向")
            cv.create_text(20, 22, anchor="w", text=word, font=self.fb, fill=C["ink"])
            cv.create_text(20, 44, anchor="w", text=f"相関係数 {r:+.2f}　{len(pts)}日分　（同時に動く傾向を示すだけで、原因とは限りません）", font=self.fs, fill=C["sub"])
            L, R, T, B = 80, W - 30, 80, H - 50

            def scale(vs, k):
                lo, hi = min(vs), max(vs)
                g = (hi - lo) * .06 or METRICS[k]["sd"]
                return lo - g, hi + g
            x0, x1 = scale([p[0] for p in pts], kx)
            y0, y1 = scale([p[1] for p in pts], ky)
            X = lambda v: L + (v - x0) / (x1 - x0) * (R - L)
            Y = lambda v: B - (v - y0) / (y1 - y0) * (B - T)
            tdec = lambda ts: 0 if all(abs(t - round(t)) < 1e-6 for t in ts) else 1
            ty = nice_ticks(y0, y1, 5)
            for t in ty:
                cv.create_line(L, Y(t), R, Y(t), fill=C["line"])
                cv.create_text(L - 6, Y(t), text=f"{t:,.{tdec(ty)}f}", anchor="e", font=self.fs, fill=C["sub"])
            tx = nice_ticks(x0, x1, 6)
            for t in tx:
                cv.create_text(X(t), B + 12, text=f"{t:,.{tdec(tx)}f}", font=self.fs, fill=C["sub"])
            unit = lambda k: METRICS[k]["name"] + (f"（{METRICS[k]['unit']}）" if METRICS[k]["unit"] else "")
            cv.create_text((L + R) / 2, B + 34, text="ある日の" + unit(kx), font=self.f, fill=C["ink"])
            cv.create_text(L, T - 16, text=self.lag.get() + "の" + unit(ky), anchor="w", font=self.f, fill=C["ink"])
            tip = cv.create_text(R, 22, anchor="e", font=self.f, fill=C["ink"])
            for a_, b_, d in pts:
                o = cv.create_oval(X(a_) - 4, Y(b_) - 4, X(a_) + 4, Y(b_) + 4, fill=C["garmin"], outline=C["card"])
                s = f"{dlabel(d)}　{fmt(kx, a_)} → {fmt(ky, b_)}"
                cv.tag_bind(o, "<Enter>", lambda e, s=s: cv.itemconfigure(tip, text=s))
                cv.tag_bind(o, "<Leave>", lambda e: cv.itemconfigure(tip, text=""))
            n = len(pts)
            mx, my = sum(p[0] for p in pts) / n, sum(p[1] for p in pts) / n
            slope = sum((p[0] - mx) * (p[1] - my) for p in pts) / sum((p[0] - mx) ** 2 for p in pts)
            if a >= .2:
                px0, px1 = min(p[0] for p in pts), max(p[0] for p in pts)
                cv.create_line(X(px0), Y(my + slope * (px0 - mx)), X(px1), Y(my + slope * (px1 - mx)), fill=C["sub"], width=2, dash=(6, 4))

        # ------------------------------------------------ 取り込み・設定
        def _build_setup(self):
            tab = self.tab_setup = tk.Frame(self.nb, bg=C["bg"])
            self.nb.add(tab, text="  取り込み・設定  ")

            def card(title, r, c, span=1):
                f = tk.LabelFrame(tab, text=" " + title + " ", bg=C["card"], font=self.fb, padx=12, pady=8)
                f.grid(row=r, column=c, columnspan=span, sticky="nsew", padx=8, pady=8)
                return f

            def text(f, s, **kw):
                w = tk.Label(f, text=s, bg=C["card"], justify="left", anchor="w", wraplength=590, **kw)
                w.pack(fill="x", pady=2)
                return w

            def buttons(f, *bs):
                r = tk.Frame(f, bg=C["card"])
                r.pack(fill="x", pady=4)
                for s, cmd in bs:
                    ttk.Button(r, text=s, command=cmd).pack(side="left", padx=(0, 6))
            tab.columnconfigure((0, 1), weight=1, uniform="a")
            f = card("Garmin Connect（Fenix 8）", 0, 0)
            self.g_state = text(f, "", font=self.fb)
            text(f, "はじめの1回だけ：① 部品を入れる → ② ログイン。あとは［今すぐ更新］か、開いたときに自動で取り込みます。")
            buttons(f, ("① 部品を入れる・新しくする", self.install_lib), ("② ログイン…", self.garmin_login), ("ログアウト", self.garmin_logout))
            text(f, "Garmin は個人向けの公式の取り込み口を出していないため、非公式の部品（garminconnect）を使います。Garmin 側の変更で"
                    "急に使えなくなることがあります（そのときは①で新しくしてください）。パスワードは保存しません。", fg=C["sub"], font=self.fs)
            f = card("Health Planet（タニタ体組成計）", 0, 1)
            self.h_state = text(f, "", font=self.fb)
            g = tk.Frame(f, bg=C["card"])
            g.pack(fill="x")
            self.h_id, self.h_sec, self.h_code = tk.StringVar(value=self.hp.c.get("client_id", "")), tk.StringVar(
                value=self.hp.c.get("client_secret", "")), tk.StringVar()
            for i, (s, v, hide) in enumerate((("① Client ID", self.h_id, ""), ("　 Client secret", self.h_sec, "•"), ("③ 出てきたコード", self.h_code, ""))):
                tk.Label(g, text=s, bg=C["card"], anchor="w").grid(row=i, column=0, sticky="w", pady=2)
                ttk.Entry(g, textvariable=v, show=hide).grid(row=i, column=1, sticky="ew", padx=6)
            g.columnconfigure(1, weight=1)
            buttons(f, ("① 登録ページを開く", lambda: self.web(HealthPlanet.HOST + "/apis_account.do")),
                    ("② 認証ページを開く", self.hp_auth), ("④ つなぐ", self.hp_connect))
            text(f, "登録ページでは、アプリケーションタイプに「クライアントアプリケーション」を選びます。公式の取り込み口で取れるのは体重と体脂肪率だけです。"
                    "筋肉量などは「体組成の記録」に入力するか、表を取り込んでください。", fg=C["sub"], font=self.fs)
            f = card("取り込み", 1, 0)
            self.auto = tk.BooleanVar(value=self.conf.get("auto", True))
            tk.Checkbutton(f, text="開いたときに自動で更新する", variable=self.auto, bg=C["card"], command=self._auto, anchor="w").pack(fill="x")
            text(f, "ふだんは前回の3日前から今日まで、はじめは半年分を取り込みます。もっと前の分は次のボタンで。")
            buttons(f, ("1年分を取り込む", lambda: self.sync(365)), ("3年分を取り込む", lambda: self.sync(365 * 3)))
            self.err_lbl = text(f, "", fg=STATE["warn"][1])
            f = card("からだ・データ", 1, 1)
            g = tk.Frame(f, bg=C["card"])
            g.pack(fill="x")
            self.sv = {}
            for i, (k, s) in enumerate((("height", "身長（cm。BMI の計算に使う）"), ("goal_weight", "目標の体重（kg）"))):
                tk.Label(g, text=s, bg=C["card"]).grid(row=i, column=0, sticky="w", pady=2)
                v = self.sv[k] = tk.StringVar(value=str((self.doc["settings"].get("main") or {}).get(k) or ""))
                e = ttk.Entry(g, textvariable=v, width=8)
                e.grid(row=i, column=1, padx=6)
                for ev in ("<FocusOut>", "<Return>"):
                    e.bind(ev, lambda _e, k=k: self._setting(k))
            text(f, "データの保存先")
            self.path_lbl = text(f, self.store.path if self.store else "（見本）", fg=C["sub"], font=self.fs)
            buttons(f, ("保存先を変える…", self.change_folder), ("バックアップから、消えたものを戻す…", self.restore))
            text(f, "この画面の判定は、自分のふだんの値との比較です。病気の診断には使えません。", fg=C["sub"], font=self.fs)
            self.states()

        def states(self):
            e = GarminSource.lib()
            self.g_state.config(text="⚠ " + e if e else "✓ ログイン済み" if self.garmin.ready() else "まだログインしていません")
            self.h_state.config(text="✓ つながっています" if self.hp.ready() else "まだつながっていません")

        def web(self, url):
            import webbrowser
            webbrowser.open(url)

        def _auto(self):
            self.conf["auto"] = self.auto.get()
            if not self.demo:
                save_conf(self.conf)

        def _setting(self, k):
            s = self.sv[k].get().strip()
            v = parse_number(s) if s else None
            lim = {"height": (80, 250), "goal_weight": (20, 250)}[k]
            main = self.doc["settings"].setdefault("main", {})
            if s and (v is None or not lim[0] <= v <= lim[1]):
                self.say(f"{lim[0]}〜{lim[1]} の数字で入力してください")
                self.sv[k].set(str(main.get(k) or ""))
            elif v != main.get(k):
                touch(main)[k] = v
                self.mark()
                self.refresh()

        def restore(self):
            if self.demo or not messagebox.askyesno("Health_Navi", "すべてのバックアップを調べて、今は無くなっている記録だけを足します。\n"
                                                    "今ある記録・入力は変えません。続けますか？"):
                return
            n = 0
            for p in self.store.backups():
                try:
                    n += fill_missing(self.doc, normalize(self.store.read_backup(p)))
                except (OSError, ValueError, EOFError):
                    pass
            if n:
                self.mark()
                self.refresh()
            messagebox.showinfo("Health_Navi", f"{n}件を戻しました。" if n else "無くなっている記録はありませんでした。")

        # --- 別の処理で動かす
        def bg(self, label, work, done):
            """work を裏で動かし、終わったら done(結果, エラー)"""
            if self.busy:
                self.say("ほかの処理が終わるまで待ってください")
                return
            self.busy = True
            self.sync_btn.state(["disabled"])
            self.say(label)

            def run():
                try:
                    self.q.put(("done", done, work(), None))
                except Exception as e:
                    self.q.put(("done", done, None, e))
            threading.Thread(target=run, daemon=True).start()

        def _poll(self):
            try:
                while True:
                    m = self.q.get_nowait()
                    if m[0] == "say":
                        self.say(m[1])
                    elif m[0] == "saved":
                        self._saved(m[1], m[2])
                    elif m[0] == "savefail":
                        self.saving = False
                        self.dirty = True
                        self.say(f"⚠ 保存できませんでした。10秒後にやり直します：{m[1]}")
                        self._save_job = self.root.after(10000, self._save_bg)
                    elif m[0] == "done":
                        self.busy = False
                        self.sync_btn.state(["!disabled"])
                        m[1](m[2], m[3])
            except queue.Empty:
                pass
            self.root.after(100, self._poll)

        def install_lib(self):
            if sys.version_info < (3, 12):
                messagebox.showwarning("Health_Navi", GarminSource.lib() + "。\nhttps://www.python.org/ から新しい Python を入れてください。")
                return
            if not messagebox.askyesno("Health_Navi", "Garmin の取り込みに使う部品（garminconnect）を、インターネットから入れます。続けますか？"):
                return

            def work():
                import subprocess
                exe = sys.executable
                r = subprocess.run([exe, "-m", "pip", "install", "--upgrade", "garminconnect>=0.3.23"], capture_output=True, text=True,
                                   errors="replace", timeout=600, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                if r.returncode:
                    raise RuntimeError((r.stderr or r.stdout)[-600:])

            def done(_, e):
                importlib.invalidate_caches()
                self.states()
                self.say("部品を入れられませんでした" if e else "部品を入れました。新しくしたときは、Health_Navi を開き直してください")
                if e:
                    messagebox.showerror("Health_Navi", f"部品を入れられませんでした。\n{e}")
            self.bg("部品を入れています…（1〜2分）", work, done)

        def ask(self, title, fields, note):
            """小さな入力画面。[(名前, 隠すか)] → 値の一覧 か None"""
            w = tk.Toplevel(self.root, padx=16, pady=12)
            w.title(title)
            w.transient(self.root)
            out, vs = [], []
            tk.Label(w, text=note, justify="left", wraplength=360).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))
            for i, (s, hide) in enumerate(fields):
                tk.Label(w, text=s).grid(row=i + 1, column=0, sticky="w")
                v = tk.StringVar()
                e = ttk.Entry(w, textvariable=v, show="•" if hide else "", width=34)
                e.grid(row=i + 1, column=1, padx=6, pady=3)
                vs.append(v)
                if i == 0:
                    e.focus_set()

            def ok(_=None):
                if all(v.get().strip() for v in vs):
                    out.extend(v.get() for v in vs)
                    w.destroy()
            b = tk.Frame(w)
            b.grid(row=9, column=0, columnspan=2, sticky="e", pady=(8, 0))
            ttk.Button(b, text="OK", command=ok).pack(side="left", padx=4)
            ttk.Button(b, text="やめる", command=w.destroy).pack(side="left")
            w.bind("<Return>", ok)
            w.bind("<Escape>", lambda e: w.destroy())
            w.geometry(f"+{self.root.winfo_rootx() + 200}+{self.root.winfo_rooty() + 150}")
            w.grab_set()
            self.root.wait_window(w)
            return out or None

        def garmin_login(self):
            e = GarminSource.lib()
            if e:
                messagebox.showwarning("Health_Navi", e + "。先に①を押してください。")
                return
            if self.busy:
                self.say("ほかの処理が終わるまで待ってください")
                return
            r = self.ask("Garmin にログイン", (("メールアドレス", False), ("パスワード", True)),
                         "Garmin Connect のメールアドレスとパスワードを入れてください。Garmin に送るだけで、保存しません。")
            if r:
                self.bg("Garmin にログインしています…", lambda: self.garmin.login(r[0].strip(), r[1]), self._logged)

        def _logged(self, state, e):
            if e:
                self.say("Garmin にログインできませんでした")
                messagebox.showerror("Health_Navi", "ログインできませんでした。\nメールアドレスとパスワードを確かめてください。"
                                     f"何度も続けると、Garmin にしばらく止められることがあります。\n\n{type(e).__name__}: {str(e)[:400]}")
            elif state is not None:
                c = self.ask("確認コード", (("コード", False),), "Garmin からメールなどで届いた確認コードを入れてください。")
                if c:
                    self.bg("確認しています…", lambda: self.garmin.resume(state, c[0]), self._logged)
                    return
                self.say("ログインをやめました")
            else:
                self.say("Garmin にログインしました")
                self.states()
                self.sync()
                return
            self.states()

        def garmin_logout(self):
            if not self.busy and messagebox.askyesno("Health_Navi", "Garmin からログアウトしますか？（取り込んだ記録は残ります）"):
                self.garmin.logout()
                self.states()

        def hp_auth(self):
            i, s = self.h_id.get().strip(), self.h_sec.get().strip()
            if not i or not s:
                messagebox.showinfo("Health_Navi", "先に、登録ページで Client ID と Client secret を取り、欄に入れてください。")
                return
            self.hp.c.update(client_id=i, client_secret=s)
            if not self.demo:
                save_conf(self.conf)
            self.web(self.hp.auth_url())
            self.say("開いたページで許可すると、コードが出ます。10分以内に③に貼り付けて［④ つなぐ］を押してください")

        def hp_connect(self):
            code = self.h_code.get().strip()
            if not code or not self.hp.c.get("client_id"):
                messagebox.showinfo("Health_Navi", "先に［② 認証ページを開く］で許可し、出てきたコードを③に貼り付けてください。")
                return

            def done(_, e):
                self.states()
                if e:
                    self.say("Health Planet につなげませんでした")
                    messagebox.showerror("Health_Navi", f"つなげませんでした。\n{e}")
                    return
                self.h_code.set("")
                save_conf(self.conf)
                self.states()
                self.sync()
            self.bg("Health Planet につないでいます…", lambda: self.hp.connect(code), done)

        def sync(self, days=None):
            if self.demo:
                self.say("見本なので取り込みません")
                return
            use_g, use_h = self.garmin.ready() and not GarminSource.lib(), self.hp.ready()
            if not (use_g or use_h):
                self.nb.select(self.tab_setup)
                self.say("Garmin か Health Planet を、この画面でつないでください")
                return
            today, last = dt.date.today(), dict(self.conf.get("last") or {})

            def since(k):
                if days:
                    return today - dt.timedelta(days=days - 1)
                return min(day(last[k]), today) - dt.timedelta(days=3) if last.get(k) else today - dt.timedelta(days=181)

            def work():
                say = lambda s: self.q.put(("say", s + " を取り込んでいます…"))
                res = {"errs": []}
                for k, on, src in (("h", use_h, self.hp), ("g", use_g, self.garmin)):
                    if on:
                        try:
                            res[k] = src.fetch(since(k), today, say)
                        except Exception as e:      # 片方がだめでも、もう片方は入れる
                            name = "Health Planet" if k == "h" else "Garmin"
                            res["errs"].append((name, str(e) if isinstance(e, src.NeedLogin) else
                                                f"取り込めませんでした（{type(e).__name__}: {str(e)[:200]}）"))
                return res

            def done(res, e):
                if e:
                    self.say(f"取り込めませんでした：{e}")
                    return
                n, errs = 0, list(res["errs"])
                if "h" in res:
                    n += sum(body_put(self.doc, t, v, "Health Planet") for t, v in res["h"])
                    last["h"] = iso(today)
                if "g" in res:
                    gd, ga, ge = res["g"]
                    n += sum(rec_put(self.doc, "garmin", d, v) for d, v in gd.items())
                    n += sum(rec_put(self.doc, "acts", i, v) for i, v in ga.items())
                    errs += ge
                    if not ge:      # 取れなかったものがあれば、次も同じ所から取り直す
                        last["g"] = iso(today)
                self.conf["last"] = last
                save_conf(self.conf)
                if n:
                    self.mark()
                    self.refresh()
                self.states()
                self.err_lbl.config(text="\n".join(f"⚠ {a}：{b}" for a, b in errs))
                self.say(f"更新しました {time.strftime('%H:%M')}（{n}件の新しい記録）" +
                         ("　⚠ 取れなかったもの：" + "・".join(a for a, _ in errs) + "（取り込み・設定の画面）" if errs else ""))
            self.bg("取り込んでいます…", work, done)

    class BodyGrid:
        """体組成の表。エクセルと同じ操作：文字を打つと入力、Enter・Tab で右の欄へ、行を離れたら日付順に並べ替える"""
        COLS = ("x", "date", "time") + BODY_FIELDS + ("src",)
        DATA = ("date", "time") + BODY_FIELDS

        def __init__(self, app, tab):
            self.app, self.ed, self.cur, self.moved, self.undo = app, None, None, False, []
            bar = tk.Frame(tab, bg=C["bg"])
            bar.pack(fill="x")
            for s, cmd in (("コピーした表を取り込む", self.paste), ("CSV ファイルを取り込む…", self.open_csv), ("ゴミ箱…", self.trash)):
                ttk.Button(bar, text=s, command=cmd).pack(side="left", padx=(8, 0), pady=8)
            tk.Label(bar, text="セルを選んで数字を打つと入力。Enter・Tab で次の欄。Ctrl+Z で元に戻す", bg=C["bg"], fg=C["sub"], font=app.fs).pack(side="left", padx=12)
            f = tk.Frame(tab)
            f.pack(fill="both", expand=True, padx=8, pady=(0, 8))
            t = self.t = ttk.Treeview(f, columns=self.COLS, show="headings", selectmode="none")
            sb = ttk.Scrollbar(f, orient="vertical", command=self._scroll)
            t.configure(yscrollcommand=lambda *a: (sb.set(*a), self.app.root.after_idle(self._frame)))
            sb.pack(side="right", fill="y")
            t.pack(fill="both", expand=True)
            for c in self.COLS:
                m = METRICS.get(c)
                name = {"x": "", "date": "日付", "time": "時刻", "src": "入り方"}[c] if m is None else (
                    m["name"] + (f"（{m['unit']}）" if m["unit"] else ""))
                t.heading(c, text=name)
                t.column(c, width={"x": 34, "date": 110, "time": 64, "src": 110}.get(c, 100), stretch=c != "x", anchor="center" if m is None else "e")
            self.box = [tk.Frame(t, bg=C["accent"]) for _ in range(4)]
            t.bind("<Button-1>", self._press)
            t.bind("<Double-1>", lambda e: self.edit())
            t.bind("<Key>", self._key)
            t.bind("<Configure>", lambda e: self.app.root.after_idle(self._frame))
            t.bind("<FocusOut>", lambda e: self.app.root.after_idle(self._focus_out))
            t.bind("<Control-z>", self._undo)
            self.menu = tk.Menu(t, tearoff=0)
            self.menu.add_command(label="この行を削除（ゴミ箱へ）", command=lambda: self.delete(self.cur and self.cur[0]))
            t.bind("<Button-3>", self._right)
            self.reload()

        def _scroll(self, *a):
            self.commit()
            self.t.yview(*a)

        def rec(self, rid):
            return self.app.doc["body"].get(rid)

        def _values(self, r):
            out = ["✕", r["dt"][:10].replace("-", "/"), r["dt"][11:16]]
            for k in BODY_FIELDS:
                v = body_val(r, k)
                out.append("" if v is None else f"{v:.{METRICS[k]['dec']}f}")
            return out + [(r.get("src") or "") + ("＋手直し" if r.get("man") and r.get("src") != "入力" else "")]

        def reload(self):
            """日付順に並べ直す"""
            if self.ed:
                return
            t, y = self.t, self.t.yview()[0]
            t.delete(*t.get_children())
            rows = [(r["dt"], k) for k, r in self.app.doc["body"].items() if not r.get("del") and r.get("dt")]
            for _, k in sorted(rows):
                t.insert("", "end", iid=k, values=self._values(self.rec(k)))
            t.insert("", "end", iid="new", values=["", "＋ 新しい測定"], tags="new")
            t.tag_configure("new", foreground=C["accent"])
            self.moved = False
            if self.cur and not t.exists(self.cur[0]):
                self.cur = None
            t.yview_moveto(y)
            self.app.root.after_idle(self._frame)

        def shown(self):
            if not self.cur:
                self.select("new", "weight")
            self.t.focus_set()

        def leave(self):
            """ほかの画面へ移った"""
            self.commit()
            if self.moved:
                self.reload()

        def _focus_out(self):
            if not self.ed and self.moved and self.app.root.focus_get() is not self.t:
                self.reload()

        def _frame(self):
            """選んだセルの枠"""
            b = self.t.bbox(*self.cur) if self.cur and self.t.exists(self.cur[0]) else None
            if not b:
                for f in self.box:
                    f.place_forget()
                return
            x, y, w, h = b
            for f, g in zip(self.box, ((x, y, w, 2), (x, y + h - 2, w, 2), (x, y, 2, h), (x + w - 2, y, 2, h))):
                f.place(x=g[0], y=g[1], width=g[2], height=g[3])

        def select(self, rid, col):
            self.commit()
            if self.cur and self.cur[0] != rid and self.moved:
                self.reload()
            self.cur = (rid, col)
            self.t.see(rid)
            self.t.focus_set()
            self.app.root.after_idle(self._frame)

        def _hit(self, e):
            rid, c = self.t.identify_row(e.y), self.t.identify_column(e.x)
            return (rid, self.COLS[int(c[1:]) - 1]) if rid and c and c != "#0" else (None, None)

        def _press(self, e):
            if self.t.identify_region(e.x, e.y) != "cell":
                self.commit()
                return None
            rid, col = self._hit(e)
            if col == "x":
                self.commit()
                if rid != "new":
                    self.delete(rid)
            elif rid:
                self.select(rid, "weight" if rid == "new" and col == "src" else col)
            return "break"

        def _right(self, e):
            rid, col = self._hit(e)
            if rid and rid != "new":
                self.select(rid, col if col != "x" else "date")
                self.menu.tk_popup(e.x_root, e.y_root)

        def _step(self, dx, dy=0):
            rid, col = self.cur
            if dy:
                ids = self.t.get_children()
                self.select(ids[max(0, min(len(ids) - 1, ids.index(rid) + dy))], col)
                return
            i = (self.DATA.index(col) if col in self.DATA else len(self.DATA) - 1) + dx
            if 0 <= i < len(self.DATA):
                self.select(rid, self.DATA[i])
            elif i >= len(self.DATA):     # 行の入力が終わった → 並べ替えて次の行へ
                self.commit()
                rid = self.cur[0]
                self.reload()
                n = self.t.next(rid) if self.t.exists(rid) else "new"
                self.select(n or "new", "weight" if (n or "new") == "new" else "date")

        def _key(self, e):
            if not self.cur:
                return None
            k = e.keysym
            moves = {"Return": (1, 0), "KP_Enter": (1, 0), "Tab": (1, 0), "Right": (1, 0), "Left": (-1, 0), "ISO_Left_Tab": (-1, 0),
                     "Up": (0, -1), "Down": (0, 1)}
            if k in moves:
                back = k in ("Tab", "Return") and e.state & 1
                self._step(*((-1, 0) if back else moves[k]))
                return "break"
            if k == "F2":
                self.edit()
                return "break"
            if k in ("Delete", "BackSpace"):
                self.edit("")
                return "break"
            if e.char and e.char.isprintable() and not (e.state & 4):
                self.edit(e.char)
                return "break"
            return None

        def edit(self, text=None):
            if not self.cur or self.ed or self.cur[1] not in self.DATA:
                return
            rid, col = self.cur
            self.t.see(rid)
            self.t.update_idletasks()
            b = self.t.bbox(rid, col)
            if not b:
                return
            old = self.t.set(rid, col) if rid != "new" else ""
            e = self.ed = tk.Entry(self.t, font=self.app.f, bd=0, highlightthickness=0, justify="left" if col in ("date", "time") else "right")
            e.insert(0, old if text is None else text)
            self._old = old
            e.place(x=b[0] + 2, y=b[1] + 2, width=b[2] - 4, height=b[3] - 4)
            e.focus_set()
            e.icursor("end")
            go = lambda dx, dy=0: (self.commit(), self._step(dx, dy), "break")[2]
            for ks, a in (("<Return>", (1,)), ("<KP_Enter>", (1,)), ("<Tab>", (1,)), ("<Shift-Tab>", (-1,)), ("<Shift-Return>", (-1,)),
                          ("<Up>", (0, -1)), ("<Down>", (0, 1))):
                e.bind(ks, lambda _e, a=a: go(*a))
            if sys.platform.startswith("linux"):
                e.bind("<ISO_Left_Tab>", lambda _e: go(-1))
            e.bind("<Left>", lambda _e: go(-1) if e.index("insert") == 0 else None)
            e.bind("<Right>", lambda _e: go(1) if e.index("insert") == e.index("end") else None)
            e.bind("<Escape>", lambda _e: self._close())
            e.bind("<FocusOut>", lambda _e: self.commit())

        def _close(self):
            e, self.ed = self.ed, None
            if e:
                s = e.get()
                e.destroy()
                self.t.focus_set()
                return s
            return None

        def commit(self):
            """入力中のセルを決める"""
            if not self.ed:
                return
            s = self._close().strip()
            rid, col = self.cur
            if s == self._old or (rid == "new" and not s):
                return
            if col == "date":
                v, msg = parse_date(s), "日付は 2026/12/27 のように入れてください"
                if v and v > iso(dt.date.today()):
                    v, msg = None, "先の日付は入れられません"
            elif col == "time":
                v, msg = parse_time(s) or (re.fullmatch(r"\d{3,4}", s) and parse_time(s[:-2] + ":" + s[-2:])) or None, "時刻は 7:10 のように入れてください"
            else:
                lo, hi = BODY_RANGE[col]
                v, msg = parse_number(s) if s else None, f"{METRICS[col]['name']}は {lo}〜{hi} の数字で入れてください"
                if s and (v is None or not lo <= v <= hi):
                    v = "bad"
            if v == "bad" or (v is None and col in ("date", "time")):
                self.app.say("⚠ " + msg)
                self.app.root.bell()
                return
            body = self.app.doc["body"]
            if rid == "new":
                rid = "in-" + uuid.uuid4().hex[:12]
                body[rid] = {"dt": time.strftime("%Y-%m-%dT%H:%M"), "src": "入力", "man": {}}
                self._remember(rid, None)
                self.t.insert("", self.t.index("new"), iid=rid)
                self.cur = (rid, col)
            else:
                self._remember(rid, copy.deepcopy(body[rid]))
            r = body[rid]
            if col == "date":
                r["dt"] = v + (r["dt"][10:] or "")
            elif col == "time":
                r["dt"] = r["dt"][:10] + "T" + v
            else:
                r.setdefault("man", {})[col] = v
            touch(r)
            self.t.item(rid, values=self._values(r))
            self.moved = True
            self._changed()

        def _changed(self):
            a = self.app
            a.mark()
            a.table = daily_table(a.doc)
            a.draw()
            a.fill_day()

        def _remember(self, rid, old):
            self.undo = self.undo[-29:] + [(rid, old)]

        def _undo(self, _=None):
            if self.undo:
                rid, old = self.undo.pop()
                r = self.rec(rid)
                if r is None:
                    return "break"
                if old is None:
                    r["del"] = utcnow()
                else:
                    # 無い項目は「空」と書く（ほかの PC の中身とまとめたときに戻らないように）
                    man = dict({k: (old.get("v") or {}).get(k) for k in (r.get("man") or {})}, **(old.get("man") or {}))
                    r.update(old)
                    r["man"] = man
                    r["del"] = old.get("del")
                touch(r)
                self.reload()
                self._changed()
            return "break"

        def delete(self, rid):
            r = rid and self.rec(rid)
            if not r or not messagebox.askyesno("Health_Navi", f"{r['dt'].replace('T', ' ')} の測定を削除しますか？\n（ゴミ箱から戻せます）"):
                return
            self._remember(rid, copy.deepcopy(r))
            r["del"] = utcnow()
            touch(r)
            self.reload()
            self._changed()

        def trash(self):
            w = tk.Toplevel(self.app.root)
            w.title("ゴミ箱")
            w.transient(self.app.root)
            lb = tk.Listbox(w, width=60, height=14, font=self.app.f)
            lb.pack(fill="both", expand=True, padx=10, pady=10)
            ids = []

            def fill():
                lb.delete(0, "end")
                ids[:] = sorted((k for k, r in self.app.doc["body"].items() if r.get("del")), key=lambda k: self.rec(k)["del"], reverse=True)
                for k in ids:
                    r = self.rec(k)
                    lb.insert("end", r["dt"].replace("T", " ") + "　" + "　".join(
                        f"{METRICS[x]['name']} {fmt(x, body_val(r, x))}" for x in BODY_FIELDS if body_val(r, x) is not None))

            def back():
                for i in lb.curselection():
                    r = self.rec(ids[i])
                    r["del"] = None
                    touch(r)
                fill()
                self.reload()
                self._changed()
            ttk.Button(w, text="選んだものを元に戻す", command=back).pack(pady=(0, 10))
            fill()

        def paste(self):
            try:
                s = self.app.root.clipboard_get()
            except tk.TclError:
                s = ""
            self._import(s, "コピーした表")

        def open_csv(self):
            p = filedialog.askopenfilename(title="CSV ファイル", filetypes=[("表", "*.csv *.tsv *.txt"), ("すべて", "*.*")])
            if p:
                try:
                    self._import(read_text(p), os.path.basename(p))
                except (OSError, ValueError) as e:
                    messagebox.showerror("Health_Navi", f"読めませんでした。\n{e}")

        def _import(self, text, name):
            try:
                rows, cols = parse_table(text)
            except (ValueError, csv.Error) as e:
                messagebox.showwarning("Health_Navi", f"{name}を読めませんでした。\n{e}\n\n1行目に「日付」「体重」「体脂肪率」「筋肉量」などの見出しがある表を使ってください。")
                return
            if not rows:
                messagebox.showwarning("Health_Navi", "取り込める行がありませんでした。")
                return
            if messagebox.askyesno("Health_Navi", f"{len(rows)}件（{min(r[0] for r in rows)[:10]}〜{max(r[0] for r in rows)[:10]}）を取り込みますか？\n"
                                   f"読めた項目：{'・'.join(cols)}\n\n手で直した値は変えません。"):
                n = sum(body_put(self.app.doc, t, v, "表") for t, v in rows)
                self.reload()
                self._changed()
                self.app.say(f"{n}件を取り込みました（{len(rows) - n}件は同じ内容）")

    root = tk.Tk()
    app = App(root)
    return root, app


_lock_file = None


def single_instance():
    """二重に起動しない（OS のロックなので、異常終了しても残らない）"""
    global _lock_file
    try:
        f = open(os.path.join(HOME, ".health_navi.lock"), "a+")
    except OSError:
        return True
    try:
        if sys.platform.startswith("win"):
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return False
    _lock_file = f
    return True


def main():
    demo = "--demo" in sys.argv[1:]
    if not demo and not single_instance():
        import tkinter as tk
        from tkinter import messagebox
        r = tk.Tk()
        r.withdraw()
        messagebox.showinfo("Health_Navi", "Health_Navi はすでに開いています。")
        return
    root, app = run_gui(demo)
    if app.doc is None:     # 保存先を決めずにやめた・データを開けなかった
        return
    try:
        root.mainloop()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
# END OF FILE
