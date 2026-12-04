#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BTC Desk — 규칙 백테스트 엔진

타임프레임별로 지표 규칙이 과거에 실제로 통했는지 검증한다.
모든 지표는 증분(streaming) 계산이며, 각 시점에서 그 시점까지의 데이터만 사용한다.
(미래참조 없음. 신호는 봉 종가 확정 시점에 발생, 진입은 다음 봉 시가로 간주)

출력: data/backtest.json
"""
import json, os, time, math, urllib.request
from datetime import datetime, timezone, timedelta

BASE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(BASE, "data")
CACHE = os.path.join(OUT, "candles")
JST = timezone(timedelta(hours=9))

# 타임프레임별 수집 목표 (봉 수)
TFS = [
    ("15m", "15분", 35000, 96),    # 약 1년, 하루 96봉
    ("1H",  "1시간", 20000, 24),   # 약 2.3년
    ("4H",  "4시간", 10000, 6),    # 약 4.5년
    ("1D",  "일봉",   2000, 1),    # 약 5.5년
]


def http_json(url, retries=4):
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read())
        except Exception as e:
            last = e
            time.sleep(1.0 + i)
    raise last


def _load_cache(bar):
    cf = os.path.join(CACHE, f"{bar}.json")
    if not os.path.exists(cf):
        return []
    try:
        d = json.load(open(cf, encoding="utf-8"))
        return [r for r in d if isinstance(r, list) and len(r) >= 5]
    except Exception as e:
        print(f"  {bar}: 캐시 읽기 실패({type(e).__name__}) — 새로 수집")
        return []


def fetch(bar, need, save=True):
    """OKX 봉 수집. 캐시를 기반으로 '캐시 마지막 봉 이후'만 받아서 이어 붙인다.

    예전에는 캐시가 있으면 그대로 반환해서, 캐시가 리포에 커밋된 뒤로는
    데이터가 영영 갱신되지 않았다(2026-09-20 에서 정지). 지금은 매번 최신
    구간을 받아 병합한다. 수집이 실패하면 캐시만으로 계속 진행하되 로그로 알린다.

    - 미확정 봉(confirm=0, 아직 진행 중인 봉)은 버린다. 신호는 확정 봉만으로 판정.
    - save=False 면 캐시 파일을 쓰지 않는다(신호 로거용: 커밋 용량 절약).
    """
    os.makedirs(CACHE, exist_ok=True)
    cache = _load_cache(bar)
    by_t = {int(r[0]): r for r in cache}
    last_t = max(by_t) if by_t else None

    got, after, stale = 0, "", False
    try:
        while True:
            url = ("https://www.okx.com/api/v5/market/history-candles"
                   f"?instId=BTC-USDT-SWAP&bar={bar}&limit=100{after}")
            d = http_json(url)["data"]
            if not d:
                break
            for r in d:
                if len(r) > 8 and r[8] == "0":
                    continue                      # 진행 중인 봉 제외
                by_t[int(r[0])] = [int(r[0]), float(r[1]), float(r[2]),
                                   float(r[3]), float(r[4])]
                got += 1
            oldest = int(d[-1][0])
            if last_t is not None and oldest <= last_t:
                break                             # 캐시와 이어졌다
            if last_t is None and len(by_t) >= need:
                break                             # 최초 수집 완료
            if got > need + 500:
                break                             # 안전장치
            after = "&after=" + d[-1][0]
            time.sleep(0.1)
    except Exception as e:
        stale = True
        print(f"  {bar}: [경고] 최신 봉 수집 실패({type(e).__name__}: {str(e)[:60]}) — 캐시로 진행")
        if cache:
            # 중간에 끊기면 캐시 끝과 새 데이터 사이에 구멍이 생긴다.
            # 구멍 난 시계열로 지표를 계산하지 않도록 받은 것을 버리고 캐시만 쓴다.
            by_t = {int(r[0]): r for r in cache}

    out = [by_t[t] for t in sorted(by_t)][-need:]
    if save and out and not stale:
        cf = os.path.join(CACHE, f"{bar}.json")
        tmp = cf + ".tmp"
        json.dump(out, open(tmp, "w"), separators=(",", ":"))
        os.replace(tmp, cf)
    new_n = sum(1 for r in out if last_t is None or r[0] > last_t)
    last_s = datetime.fromtimestamp(out[-1][0] / 1000, JST).strftime("%m-%d %H:%M") if out else "—"
    print(f"  {bar}: {len(out)}봉 (신규 {new_n}) 최종 봉 {last_s} JST"
          + (" [캐시만 사용]" if stale else ""))
    return out


# ──────────────────────────────────────────── 증분 지표
def ema_stream(vals, n):
    out = [None] * len(vals)
    if len(vals) < n:
        return out
    k = 2 / (n + 1)
    e = sum(vals[:n]) / n
    out[n - 1] = e
    for i in range(n, len(vals)):
        e = vals[i] * k + e * (1 - k)
        out[i] = e
    return out


def sma_stream(vals, n):
    out = [None] * len(vals)
    if len(vals) < n:
        return out
    s = sum(vals[:n])
    out[n - 1] = s / n
    for i in range(n, len(vals)):
        s += vals[i] - vals[i - n]
        out[i] = s / n
    return out


def rsi_stream(c, n=14):
    out = [None] * len(c)
    if len(c) < n + 1:
        return out
    g = [0.0] * len(c)
    l = [0.0] * len(c)
    for i in range(1, len(c)):
        d = c[i] - c[i - 1]
        g[i] = d if d > 0 else 0.0
        l[i] = -d if d < 0 else 0.0
    ag = sum(g[1:n + 1]) / n
    al = sum(l[1:n + 1]) / n
    out[n] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    for i in range(n + 1, len(c)):
        ag = (ag * (n - 1) + g[i]) / n
        al = (al * (n - 1) + l[i]) / n
        out[i] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    return out


def macd_stream(c, f=12, s=26, sig=9):
    ef, es = ema_stream(c, f), ema_stream(c, s)
    line = [None] * len(c)
    for i in range(len(c)):
        if ef[i] is not None and es[i] is not None:
            line[i] = ef[i] - es[i]
    idx = [i for i, v in enumerate(line) if v is not None]
    hist = [None] * len(c)
    if len(idx) >= sig:
        vals = [line[i] for i in idx]
        sg = ema_stream(vals, sig)
        for j, i in enumerate(idx):
            if sg[j] is not None:
                hist[i] = line[i] - sg[j]
    return line, hist


def atr_stream(h, l, c, n=14):
    out = [None] * len(c)
    if len(c) < n + 1:
        return out
    tr = [0.0] * len(c)
    for i in range(1, len(c)):
        tr[i] = max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
    a = sum(tr[1:n + 1]) / n
    out[n] = a
    for i in range(n + 1, len(c)):
        a = (a * (n - 1) + tr[i]) / n
        out[i] = a
    return out


def boll_stream(c, n=20, k=2):
    mid = sma_stream(c, n)
    up, lo, pb, bw = [None] * len(c), [None] * len(c), [None] * len(c), [None] * len(c)
    s = s2 = 0.0
    for i in range(len(c)):
        s += c[i]; s2 += c[i] * c[i]
        if i >= n:
            s -= c[i - n]; s2 -= c[i - n] * c[i - n]
        if i >= n - 1:
            m = s / n
            var = max(0.0, s2 / n - m * m)
            sd = math.sqrt(var)
            up[i], lo[i] = m + k * sd, m - k * sd
            if up[i] > lo[i]:
                pb[i] = (c[i] - lo[i]) / (up[i] - lo[i])
            bw[i] = (up[i] - lo[i]) / m * 100 if m else None
    return mid, up, lo, pb, bw


def rolling_mid(h, l, n):
    """(최고+최저)/2 롤링. 일목용."""
    out = [None] * len(h)
    for i in range(n - 1, len(h)):
        hi = max(h[i - n + 1:i + 1])
        lo = min(l[i - n + 1:i + 1])
        out[i] = (hi + lo) / 2
    return out


def ichimoku_stream(h, l, c):
    ten = rolling_mid(h, l, 9)
    kij = rolling_mid(h, l, 26)
    b52 = rolling_mid(h, l, 52)
    n = len(c)
    cl, ch = [None] * n, [None] * n   # 현재 봉에 드리워진 구름 (26봉 전 값)
    for i in range(n):
        j = i - 26
        if j >= 0 and ten[j] is not None and kij[j] is not None and b52[j] is not None:
            a = (ten[j] + kij[j]) / 2
            b = b52[j]
            cl[i], ch[i] = min(a, b), max(a, b)
    return ten, kij, cl, ch


# ──────────────────────────────────────────── 지표 일괄
def build(cands):
    t = [r[0] for r in cands]
    o = [r[1] for r in cands]
    h = [r[2] for r in cands]
    l = [r[3] for r in cands]
    c = [r[4] for r in cands]
    d = {"t": t, "o": o, "h": h, "l": l, "c": c, "n": len(c)}
    for p in (5, 10, 20, 50, 60, 99, 125, 200):
        d[f"sma{p}"] = sma_stream(c, p)
    d["rsi"] = rsi_stream(c)
    d["macd"], d["hist"] = macd_stream(c)
    d["atr"] = atr_stream(h, l, c)
    d["bm"], d["bu"], d["bl"], d["pb"], d["bw"] = boll_stream(c)
    d["ten"], d["kij"], d["cl"], d["ch"] = ichimoku_stream(h, l, c)
    return d


# ──────────────────────────────────────────── 규칙 정의
def _x(prev, cur):
    """상향 교차 판정 헬퍼"""
    return prev is not None and cur is not None


def rules(d, i):
    """i번째 봉 종가 확정 시점의 신호. (키, 방향) 리스트 반환."""
    out = []
    c, p = d["c"], i - 1
    if p < 1:
        return out

    def v(k, j=None):
        return d[k][i if j is None else j]

    # 1. 일목 구름 상향 돌파
    if _x(v("ch", p), v("ch")) and c[p] <= v("ch", p) and c[i] > v("ch"):
        out.append(("ichi_break_up", 1))
    if _x(v("cl", p), v("cl")) and c[p] >= v("cl", p) and c[i] < v("cl"):
        out.append(("ichi_break_dn", -1))

    # 2. 전환선/기준선 교차
    if _x(v("ten", p), v("ten")) and _x(v("kij", p), v("kij")):
        if v("ten", p) <= v("kij", p) and v("ten") > v("kij"):
            out.append(("tk_cross_up", 1))
        if v("ten", p) >= v("kij", p) and v("ten") < v("kij"):
            out.append(("tk_cross_dn", -1))

    # 3. MACD 히스토그램 전환
    if _x(v("hist", p), v("hist")):
        if v("hist", p) <= 0 < v("hist"):
            out.append(("macd_flip_up", 1))
        if v("hist", p) >= 0 > v("hist"):
            out.append(("macd_flip_dn", -1))

    # 4. RSI 과매도 탈출 / 과열 이탈
    if _x(v("rsi", p), v("rsi")):
        if v("rsi", p) < 30 <= v("rsi"):
            out.append(("rsi_os_exit", 1))
        if v("rsi", p) > 70 >= v("rsi"):
            out.append(("rsi_ob_exit", -1))

    # 5. 볼린저 하단 이탈 후 복귀 / 상단 이탈 후 복귀
    if _x(v("pb", p), v("pb")):
        if v("pb", p) < 0 <= v("pb"):
            out.append(("bb_lower_recl", 1))
        if v("pb", p) > 1 >= v("pb"):
            out.append(("bb_upper_rej", -1))

    # 6. 스퀴즈 이후 확장 (밴드폭이 직전 50봉 최저였다가 확대)
    if i >= 60 and v("bw") is not None:
        w = [x for x in d["bw"][i - 50:i] if x is not None]
        if w and v("bw", p) is not None and v("bw", p) <= min(w) * 1.05 and v("bw") > v("bw", p):
            out.append(("squeeze_up", 1 if c[i] > c[p] else -1))

    # 7. SMA200 돌파
    if _x(v("sma200", p), v("sma200")):
        if c[p] <= v("sma200", p) and c[i] > v("sma200"):
            out.append(("sma200_up", 1))
        if c[p] >= v("sma200", p) and c[i] < v("sma200"):
            out.append(("sma200_dn", -1))

    # 8. 골든/데드 크로스 (50/200)
    if _x(v("sma50", p), v("sma50")) and _x(v("sma200", p), v("sma200")):
        if v("sma50", p) <= v("sma200", p) and v("sma50") > v("sma200"):
            out.append(("golden_cross", 1))
        if v("sma50", p) >= v("sma200", p) and v("sma50") < v("sma200"):
            out.append(("death_cross", -1))

    # 9. 복합: 구름 위 + MACD 양전 + RSI 50~70
    if (v("ch") is not None and c[i] > v("ch") and v("hist") is not None and v("hist") > 0
            and v("rsi") is not None and 50 <= v("rsi") < 70):
        if not (v("hist", p) is not None and v("hist", p) > 0
                and v("ch", p) is not None and c[p] > v("ch", p)
                and v("rsi", p) is not None and 50 <= v("rsi", p) < 70):
            out.append(("combo_bull", 1))

    # 10. 복합 약세
    if (v("cl") is not None and c[i] < v("cl") and v("hist") is not None and v("hist") < 0
            and v("rsi") is not None and 30 < v("rsi") <= 50):
        if not (v("hist", p) is not None and v("hist", p) < 0
                and v("cl", p) is not None and c[p] < v("cl", p)
                and v("rsi", p) is not None and 30 < v("rsi", p) <= 50):
            out.append(("combo_bear", -1))

    return out


RULE_META = {
    "ichi_break_up":  ("일목 구름 상향 돌파", "一目 雲 上抜け", 1),
    "ichi_break_dn":  ("일목 구름 하향 이탈", "一目 雲 下抜け", -1),
    "tk_cross_up":    ("전환선 기준선 상향 교차", "転換線 基準線 上抜け", 1),
    "tk_cross_dn":    ("전환선 기준선 하향 교차", "転換線 基準線 下抜け", -1),
    "macd_flip_up":   ("MACD 히스토그램 양전", "MACD ヒスト プラス転換", 1),
    "macd_flip_dn":   ("MACD 히스토그램 음전", "MACD ヒスト マイナス転換", -1),
    "rsi_os_exit":    ("RSI 과매도 탈출 (30 상향)", "RSI 売られ過ぎ脱出", 1),
    "rsi_ob_exit":    ("RSI 과열 이탈 (70 하향)", "RSI 過熱圏離脱", -1),
    "bb_lower_recl":  ("볼린저 하단 이탈 후 복귀", "BB下限 逸脱後 回復", 1),
    "bb_upper_rej":   ("볼린저 상단 이탈 후 복귀", "BB上限 逸脱後 回帰", -1),
    "squeeze_up":     ("스퀴즈 후 확장", "スクイーズ後 拡大", 0),
    "sma200_up":      ("SMA200 상향 돌파", "SMA200 上抜け", 1),
    "sma200_dn":      ("SMA200 하향 이탈", "SMA200 下抜け", -1),
    "golden_cross":   ("골든크로스 (50/200)", "ゴールデンクロス", 1),
    "death_cross":    ("데드크로스 (50/200)", "デッドクロス", -1),
    "combo_bull":     ("복합 강세 (구름위+MACD+RSI)", "複合 強気", 1),
    "combo_bear":     ("복합 약세 (구름아래+MACD+RSI)", "複合 弱気", -1),
}


# ──────────────────────────────────────────── 평가
def evaluate(d, hold_bars, sl_atr=1.5, tp_atr=3.0):
    """각 규칙별 성과 산출.
    진입: 신호 봉의 다음 봉 시가
    청산: ATR 손절/익절 우선, 미도달 시 hold_bars 후 종가
    """
    n = d["n"]
    res = {}
    for i in range(210, n - 1):
        sigs = rules(d, i)
        if not sigs:
            continue
        atr = d["atr"][i]
        if not atr or atr <= 0:
            continue
        entry = d["o"][i + 1]
        if not entry:
            continue
        for key, side in sigs:
            if side == 0:
                side = 1 if d["c"][i] > d["c"][i - 1] else -1
            sl = entry - side * atr * sl_atr
            tp = entry + side * atr * tp_atr
            exit_px, bars, how = None, 0, "time"
            end = min(n - 1, i + 1 + hold_bars)
            for j in range(i + 1, end + 1):
                bars = j - i
                if side > 0:
                    if d["l"][j] <= sl:
                        exit_px, how = sl, "sl"; break
                    if d["h"][j] >= tp:
                        exit_px, how = tp, "tp"; break
                else:
                    if d["h"][j] >= sl:
                        exit_px, how = sl, "sl"; break
                    if d["l"][j] <= tp:
                        exit_px, how = tp, "tp"; break
            if exit_px is None:
                exit_px = d["c"][end]
            ret = (exit_px / entry - 1) * 100 * side
            # 최대 역행폭
            mae = 0.0
            for j in range(i + 1, min(end, i + bars) + 1):
                adv = (d["l"][j] / entry - 1) * 100 if side > 0 else (d["h"][j] / entry - 1) * -100
                mae = min(mae, adv)
            res.setdefault(key, []).append({
                "i": i, "t": d["t"][i], "ret": ret, "mae": mae,
                "bars": bars, "how": how, "side": side,
            })
    return res


# 왕복 수수료(테이커 0.05% × 2) + 펀딩 개략치
FEE_ROUNDTRIP = 0.10   # %
FUND_PER_8H = 0.01     # %


def stats(trades, hours_per_bar):
    """트레이드 리스트 -> 성과 지표. 표본이 적으면 None."""
    if len(trades) < 5:
        return None
    rets = [t["ret"] for t in trades]
    wins = [x for x in rets if x > 0]
    loss = [x for x in rets if x <= 0]
    avg = sum(rets) / len(rets)
    sd = math.sqrt(sum((x - avg) ** 2 for x in rets) / len(rets)) if len(rets) > 1 else 0
    avg_bars = sum(t["bars"] for t in trades) / len(trades)
    cost = FEE_ROUNDTRIP + FUND_PER_8H * (avg_bars * hours_per_bar / 8.0)
    net = avg - cost
    tnet = (net / (sd / math.sqrt(len(rets)))) if sd > 0 else 0.0
    cum, peak, mdd = 0.0, 0.0, 0.0
    for x in rets:
        cum += x; peak = max(peak, cum); mdd = min(mdd, cum - peak)
    return {
        "n": len(rets),
        "winrate": len(wins) / len(rets) * 100,
        "avg": avg, "cost": cost, "net": net, "stdev": sd, "tstat_net": tnet,
        "avg_win": (sum(wins) / len(wins)) if wins else 0,
        "avg_loss": (sum(loss) / len(loss)) if loss else 0,
        "pf": (sum(wins) / abs(sum(loss))) if loss and sum(loss) != 0 else None,
        "mdd": mdd,
        "avg_mae": sum(t["mae"] for t in trades) / len(trades),
        "avg_bars": avg_bars,
        "exit_sl": sum(1 for t in trades if t["how"] == "sl"),
        "exit_tp": sum(1 for t in trades if t["how"] == "tp"),
        "exit_time": sum(1 for t in trades if t["how"] == "time"),
    }


def regime_of(ts, regimes):
    for r in regimes:
        if r["from_ms"] <= ts <= r["to_ms"]:
            return r["key"]
    return None


def summarize(res, tf_key, tf_ko, hold_bars, hours_per_bar, split_i, regimes, n_tests):
    """학습(IS)/검증(OOS) 분할 + 국면별 분해 + 다중검정 보정."""
    out = []
    # 본페로니 보정 임계 t (양측 5% 기준 근사)
    bonf_t = 1.96 + 0.62 * math.log(max(1, n_tests))
    for key, trades in res.items():
        if len(trades) < 8:
            continue
        allst = stats(trades, hours_per_bar)
        if not allst:
            continue
        is_t = [t for t in trades if t["i"] <= split_i]
        oos_t = [t for t in trades if t["i"] > split_i]
        st_is = stats(is_t, hours_per_bar)
        st_oos = stats(oos_t, hours_per_bar)

        # 국면별
        reg = {}
        for r in regimes:
            spans = r.get("spans") or [[r["from_ms"], r["to_ms"]]]
            sub = [t for t in trades
                   if any(a <= t["t"] <= b for a, b in spans)]
            sr = stats(sub, hours_per_bar)
            if sr:
                reg[r["key"]] = {"n": sr["n"], "net": sr["net"],
                                 "winrate": sr["winrate"], "tstat_net": sr["tstat_net"]}

        # 판정: OOS 에서도 살아남고 보정 t 를 통과해야 '강'
        v = "무"
        if allst["net"] > 0 and allst["tstat_net"] >= bonf_t and st_oos and st_oos["net"] > 0:
            v = "강"
        elif allst["net"] > 0 and allst["tstat_net"] >= 1.96:
            v = "약" if (st_oos and st_oos["net"] > 0) else "과최적화"
        elif allst["net"] > 0:
            v = "무"
        if st_is and st_oos and st_is["net"] > 0 and st_oos["net"] <= 0 and st_is["tstat_net"] >= 1.5:
            v = "과최적화"

        ko, jp, side = RULE_META.get(key, (key, key, 0))
        row = {"key": key, "ko": ko, "jp": jp, "side": side,
               "tf": tf_key, "tf_ko": tf_ko, "hold": hold_bars,
               "verdict": v, "bonf_t": bonf_t,
               "is": st_is, "oos": st_oos, "regimes": reg}
        row.update(allst)
        out.append(row)
    out.sort(key=lambda x: -x["net"])
    return out


def random_control(d, hold_bars, hours_per_bar, n_sig, seed=42):
    """같은 횟수만큼 무작위 시점에 진입했을 때의 성과 (대조군)."""
    import random
    rnd = random.Random(seed)
    n = d["n"]
    pool = [i for i in range(210, n - 1) if d["atr"][i]]
    if len(pool) < 10:
        return None
    trades = []
    for _ in range(min(n_sig * 5, 3000)):
        i = rnd.choice(pool)
        side = 1 if rnd.random() < 0.5 else -1
        atr = d["atr"][i]; entry = d["o"][i + 1]
        if not entry or not atr:
            continue
        sl = entry - side * atr * 1.5
        tp = entry + side * atr * 3.0
        exit_px, bars, how = None, 0, "time"
        end = min(n - 1, i + 1 + hold_bars)
        for j in range(i + 1, end + 1):
            bars = j - i
            if side > 0:
                if d["l"][j] <= sl: exit_px, how = sl, "sl"; break
                if d["h"][j] >= tp: exit_px, how = tp, "tp"; break
            else:
                if d["h"][j] >= sl: exit_px, how = sl, "sl"; break
                if d["l"][j] <= tp: exit_px, how = tp, "tp"; break
        if exit_px is None:
            exit_px = d["c"][end]
        trades.append({"i": i, "t": d["t"][i], "ret": (exit_px / entry - 1) * 100 * side,
                       "mae": 0.0, "bars": bars, "how": how, "side": side})
    return stats(trades, hours_per_bar)


def detect_regimes(d):
    """200SMA 기준으로 상승/하락 국면 분할."""
    out, cur, start = [], None, None
    for i in range(200, d["n"]):
        m = d["sma200"][i]
        if m is None:
            continue
        st = "bull" if d["c"][i] > m else "bear"
        if cur is None:
            cur, start = st, i
        elif st != cur:
            if i - start >= 30:
                out.append({"key": cur, "from_ms": d["t"][start], "to_ms": d["t"][i - 1],
                            "bars": i - start})
                cur, start = st, i
    if cur and start is not None and d["n"] - start >= 30:
        out.append({"key": cur, "from_ms": d["t"][start], "to_ms": d["t"][d["n"] - 1],
                    "bars": d["n"] - start})
    # bull/bear 로 합산 (구간이 많아 개별 나열은 불필요)
    merged = {}
    for r in out:
        m = merged.setdefault(r["key"], {"key": r["key"], "from_ms": r["from_ms"],
                                         "to_ms": r["to_ms"], "bars": 0, "spans": []})
        m["from_ms"] = min(m["from_ms"], r["from_ms"])
        m["to_ms"] = max(m["to_ms"], r["to_ms"])
        m["bars"] += r["bars"]
        m["spans"].append([r["from_ms"], r["to_ms"]])
    return out, list(merged.values())


def main():
    os.makedirs(OUT, exist_ok=True)
    print("== 백테스트 시작 ==")
    all_res, meta = {}, {}
    n_tests = len(RULE_META) * len(TFS)     # 다중검정 총 시험 횟수
    for bar, ko, need, per_day in TFS:
        cands = fetch(bar, need)
        if len(cands) < 300:
            print(f"  {bar}: 데이터 부족, 건너뜀")
            continue
        d = build(cands)
        hold = max(6, per_day * 3)
        hpb = {"15m": 0.25, "1H": 1, "4H": 4, "1D": 24}[bar]
        split_i = int(d["n"] * 0.70)        # 앞 70% 학습 / 뒤 30% 검증
        spans, regimes = detect_regimes(d)
        t0 = time.time()
        res = evaluate(d, hold)
        rows = summarize(res, bar, ko, hold, hpb, split_i, regimes, n_tests)
        nsig = sum(len(v) for v in res.values()) // max(1, len(res))
        ctrl = random_control(d, hold, hpb, max(50, nsig))
        all_res[bar] = rows
        meta[bar] = {
            "ko": ko, "bars": len(cands), "hold": hold,
            "from": datetime.fromtimestamp(cands[0][0] / 1000, timezone.utc).strftime("%Y-%m-%d"),
            "to": datetime.fromtimestamp(cands[-1][0] / 1000, timezone.utc).strftime("%Y-%m-%d"),
            "split_date": datetime.fromtimestamp(d["t"][split_i] / 1000, timezone.utc).strftime("%Y-%m-%d"),
            "control": ctrl,
            "bonf_t": rows[0]["bonf_t"] if rows else None,
            "regime_bars": {r["key"]: r["bars"] for r in regimes},
        }
        strong = [r for r in rows if r["verdict"] == "강"]
        over = [r for r in rows if r["verdict"] == "과최적화"]
        print(f"  {bar}: 규칙 {len(rows)}개 | 강 {len(strong)} | 과최적화 {len(over)} "
              f"| 보정t {rows[0]['bonf_t']:.2f} ({time.time()-t0:.1f}초)" if rows else f"  {bar}: 없음")

    payload = {
        "generated_at_jst": datetime.now(JST).strftime("%Y-%m-%d %H:%M JST"),
        "params": {"sl_atr": 1.5, "tp_atr": 3.0, "entry": "next_bar_open",
                   "fee_roundtrip": FEE_ROUNDTRIP, "funding_per_8h": FUND_PER_8H,
                   "split": 0.70, "n_tests": n_tests},
        "meta": meta, "results": all_res,
    }
    with open(os.path.join(OUT, "backtest.json"), "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    print("== 완료: data/backtest.json ==")
    return payload


if __name__ == "__main__":
    main()
