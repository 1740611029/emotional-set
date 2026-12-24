"""野人阶段状态机受控自检（不联网、不触碰真实 data/yeren-sim.json）。"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server import yeren_sim as ys  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="yeren-stage-"))
ys.STATE_FILE = TMP / "state.json"
ys._fetch_daily = lambda code: [{"volume": 1000.0, "close": 10.0}]  # 昨日量 1000 股
INDICES: dict[str, float] = {}
ys._index_snapshot = lambda: dict(INDICES)

RESULTS: list[tuple[bool, str]] = []


def check(ok: bool, label: str) -> None:
    RESULTS.append((bool(ok), label))
    print(("PASS " if ok else "FAIL ") + label)


def reset() -> None:
    if ys.STATE_FILE.exists():
        ys.STATE_FILE.unlink()


def state() -> dict:
    return json.loads(ys.STATE_FILE.read_text(encoding="utf-8"))


def overnight() -> None:
    """把当日买入改成昨日成交，模拟隔夜底仓（T+1 解锁）。"""
    s = state()
    for t in s["trades"]:
        if t["side"] == "BUY":
            t["time"] = "2026-12-21T09:35:00+08:00"
    s["session_date"] = "2026-12-21"
    ys.STATE_FILE.write_text(json.dumps(s, ensure_ascii=False), encoding="utf-8")


def pools(zt=None, zb=(), zb_prev=()):
    return {"zt": zt or {}, "zb": set(zb), "zb_prev": set(zb_prev)}


def z(code, boards, sector, open_times=0, first_seal="10:00", seal=1e8):
    return code, {"name": code, "boards": boards, "sector": sector, "seal": seal,
                  "open_times": open_times, "first_seal": first_seal, "price": 10.0}


def cand(code, price=10.0, rule="B1", watch=None, volume=0.0, pct=10.0, rank=1,
         low=None, high=None):
    return {"code": code, "name": code, "price": price, "rank": rank, "boards": 1,
            "signals": [{"rule": rule, "evidence": "t"}], "watch": watch,
            "volume": volume, "pct": pct, "low": low if low is not None else price * 0.99,
            "high": high if high is not None else price}


def run(selected, ctx, pl, retreat=False):
    return ys.execute_trades(selected, ctx, pl, retreat, ["测试退潮"] if retreat else [])


# 1) 一字加速目送：不开新仓
reset()
pl = pools(zt=dict([z("000001", 3, "X", open_times=0, first_seal="09:25")]))
acts = run([cand("000001", watch="一字加速不接（目送）")], {"000001": cand("000001")}, pl)
check(not acts and not state()["positions"], "1 一字加速目送：不开新仓")

# 2) 首板试错 → 五板+助攻+回封进入锁仓 → 断板日不卖 → 大盘涨它不涨解除
reset()
pl = pools(zt=dict([z("000002", 1, "Y")]))
acts = run([cand("000002")], {"000002": cand("000002")}, pl)
s = state()
check(any(a["rule"] == "B-IN1" for a in acts) and s["positions"]["000002"]["stage"] == "PROBE",
      "2a 首板轻仓试错：B-IN1 买入且阶段=PROBE")
check(s["positions"]["000002"]["sellable"] == 0, "2b 当日买入 T+1 锁仓 sellable=0")

pl = pools(zt=dict([z("000002", 5, "Y", open_times=1), z("000003", 2, "Y")]))
acts = run([], {"000002": cand("000002", price=11.0)}, pl)
s = state()
check(s["positions"]["000002"]["stage"] == "LOCK" and not acts,
      "2c 五板+同题材助攻+炸板回封：进入 LOCK")
print("    lock_reason:", s["positions"]["000002"]["lock_reason"])

overnight()
INDICES.clear(); INDICES.update({"sh000001": -0.6})
acts = run([], {"000002": cand("000002", price=10.5, pct=-3.0)}, pools())
s = state()
check("000002" in s["positions"] and not acts,
      "2d 锁仓期断板且大盘下跌：不因 S7 止损、继续持有")

acts = run([], {"000002": cand("000002", price=10.5, pct=-3.0)},
           pools(), retreat=False)
INDICES.clear(); INDICES.update({"sh000001": 0.8})
acts = run([], {"000002": cand("000002", price=10.5, pct=-3.0)}, pools())
s = state()
check(any(a["rule"] == "S8" for a in acts) and "000002" not in s["positions"],
      "2e 大盘上涨而个股不涨：S8 派发解除锁仓并卖出")
INDICES.clear()

# 3) S5 双条件（同口径相邻刷新）：只缩水不放量不卖；缩水且成交放大才卖
reset()
pl = pools(zt=dict([z("000004", 2, "M")]))
run([cand("000004", volume=100.0)], {"000004": cand("000004", volume=100.0)}, pl)
overnight()
pl = pools(zt=dict([z("000004", 2, "M", seal=5e7)]))
acts = run([], {"000004": cand("000004", volume=100.0)}, pl)
check(not acts, "3a S5 封单缩水但成交未放大（同口径快照量持平）：不卖出")
pl = pools(zt=dict([z("000004", 2, "M", seal=2e7)]))
acts = run([], {"000004": cand("000004", volume=200.0)}, pl)
check(any(a["rule"] == "S5" for a in acts), "3b S5 封单缩水且成交放大：卖出")

# 4) 推仓闸门：无确认不加仓；炸板回封确认才推仓
reset()
pl = pools(zt=dict([z("000005", 2, "N")]))
run([cand("000005")], {"000005": cand("000005")}, pl)
overnight()
pl = pools(zt=dict([z("000005", 2, "N")]))
acts = run([cand("000005", volume=0.0)], {"000005": cand("000005")}, pl)
check(not acts and state()["positions"]["000005"]["stage"] == "PROBE",
      "4a 仍在涨停池但无承接无增量：不推仓")
pl = pools(zt=dict([z("000005", 2, "N", open_times=1)]))
acts = run([cand("000005")], {"000005": cand("000005")}, pl)
s = state()
check(any(a["rule"] == "B-IN2" for a in acts) and s["positions"]["000005"]["stage"] == "PUSH",
      "4b 炸板后回封确认：B-IN2 推仓且阶段=PUSH")

# 5) 非锁仓 S7 = 跌破买入日最低价（断板不卖）+ T+1 底仓限制
reset()
pl = pools(zt=dict([z("000006", 1, "P")]))
run([cand("000006")], {"000006": cand("000006")}, pl)  # entry_low = 10.0 * 0.99 = 9.9
acts = run([], {"000006": cand("000006", price=9.5, pct=-5.0)}, pools())
check(not acts and "000006" in state()["positions"],
      "5a 当日买入即跌破买入日最低价：T+1 锁仓卖不出")
overnight()
acts = run([], {"000006": cand("000006", price=9.95, pct=-0.5)}, pools())
check(not acts and "000006" in state()["positions"],
      "5b 隔夜断板但未跌破买入日最低价：不触发 S7")
acts = run([], {"000006": cand("000006", price=9.5, pct=-5.0)}, pools())
check(any(a["rule"] == "S7" for a in acts) and "000006" not in state()["positions"],
      "5c 隔夜跌破买入日最低价：S7 模式止损卖出")

# 6) 退潮总开关：锁仓也要清仓
reset()
pl = pools(zt=dict([z("000007", 5, "Q", open_times=1), z("000008", 2, "Q")]))
run([cand("000007")], {"000007": cand("000007")}, pl)
overnight()
run([], {"000007": cand("000007")}, pl)
check(state()["positions"]["000007"]["stage"] == "LOCK", "6a 前置：已进入 LOCK")
acts = run([], {"000007": cand("000007")}, pl, retreat=True)
check(any(a["rule"] == "S6" for a in acts) and not state()["positions"],
      "6b 退潮期：锁仓持仓同样清空")

# 7) 龙头确认后才开 swing；不再涨停即套利离场
reset()
pl = pools(zt=dict([z("000010", 5, "Z", open_times=1), z("000011", 2, "Z", first_seal="10:30")]))
ctx = {"000010": cand("000010", rank=1), "000011": cand("000011", rank=2)}
acts = run([], ctx, pl)
s = state()
pos = s["positions"].get("000011")
check(pos is not None and pos["sleeve"] == "swing" and pos["stage"] == "SWING",
      "7a 五板龙头确认：开同题材中军 swing 仓")
overnight()
acts = run([], {"000011": cand("000011", price=9.6, pct=-4.0)}, pools())
check(any(a["rule"] == "S7" for a in acts) and not state()["positions"],
      "7b swing 不再涨停：套利兑现后空仓")

# 8) S3 减仓兑现（只卖浮盈，不清仓）与 S1 冲高降成本（脱离炸板池 + 成本归零）
reset()
run([cand("000012")], {"000012": cand("000012")}, pools(zt=dict([z("000012", 1, "R")])))
orig_qty = state()["positions"]["000012"]["qty"]
overnight()
acts = run([], {"000012": cand("000012", price=11.0, volume=20.0)}, pools(zb={"000012"}))
s3 = [a for a in acts if a["rule"] == "S3"]
check(len(s3) == 1 and 0 < s3[0]["qty"] < orig_qty and "000012" in state()["positions"],
      "8a S3 炸板+已确认放量：只卖浮盈对应股数减仓兑现，不清仓")

reset()
run([cand("000013")], {"000013": cand("000013")}, pools(zt=dict([z("000013", 1, "T")])))
overnight()
acts = run([], {"000013": cand("000013", price=10.5, high=11.0)}, pools())
s1 = [a for a in acts if a["rule"] == "S1"]
check(len(s1) == 1 and "000013" in state()["positions"]
      and state()["positions"]["000013"]["cost"] == 0.0,
      "8b S1 非炸板冲高回落：卖出本金部分且剩余成本归零")

reset()
run([cand("000014")], {"000014": cand("000014")}, pools(zt=dict([z("000014", 1, "U")])))
acts = run([], {"000014": cand("000014", price=10.5, high=11.0)}, pools())
check(not acts and state()["positions"]["000014"]["cost"] > 0,
      "8c S1 当日买入冲高回落：T+1 卖不出且成本不归零")

# 9) 一字目送只认真一字（low=涨停价），高开秒板不误伤
pl = pools(zt=dict([z("000015", 3, "W", open_times=0, first_seal="09:25")]))
check(ys._one_word_accel("000015", pl, {"low": 10.0, "price": 10.0}),
      "9a 真一字（最低价=涨停价）：目送")
check(not ys._one_word_accel("000015", pl, {"low": 9.8, "price": 10.0}),
      "9b 高开秒板（最低价<涨停价）：不目送，保留 B2 买点")
check(not ys._one_word_accel("000015", pl, None),
      "9c 最低价缺失：按无法确认一字处理，不目送")

failed = [label for ok, label in RESULTS if not ok]
print("\n== 自检汇总 ==", f"{len(RESULTS) - len(failed)}/{len(RESULTS)} 通过")
if failed:
    print("未通过：", failed)
    sys.exit(1)
print("临时状态目录：", TMP)
