# -*- coding: utf-8 -*-
"""
把放置游戏 Mineshaft 经济配置（十六进制已解码）整理成 Excel。
输出: mineshaft_economy.xlsx
改数值后重跑即可。派生列用 Excel 活公式，方便自己调参。
"""
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

OUT = "mineshaft_economy.xlsx"

# ---------- 表1: 经营体定义 ----------
# id, 产物, barrier, 门费, 基础价, costExp%, walkSpeed, miningSpeed, initCapacity, capacityExp%, 经理价
MS = [
    ("Shaft0",   "煤 Coal",    False, 0.0,   10.0,  0, 2, 5.0,    20.0, 0,        100),
    ("Shaft1",   "煤 Coal",    False, 0.0,    1.0,  3, 2, 0.25,   1.0, 3,       3000),
    ("Shaft2",   "煤 Coal",    False, 0.0,   30.0,  3, 2, 2.5,   10.0, 3,      20000),
    ("Shaft3",   "金 Gold",    True,  0.6,   12.0,  6, 2, 0.25,   1.0, 6,     100000),
    ("Shaft4",   "金 Gold",    False, 0.0,  240.0,  6, 2, 2.5,   10.0, 6,     240000),
    ("Shaft5",   "金 Gold",    False, 0.0,    2.4,  9, 2, 75.0,  300.0, 6,    2000000),
    ("Shaft6",   "钻 Diamond", True,  48.0, 960.0,  9, 2, 0.75,   3.0, 9,   22222222),
    ("Shaft7",   "钻 Diamond", False, 0.0,   19.2, 12, 2, 7.5,   30.0, 9,  111111111),
    ("Shaft8",   "钻 Diamond", False, 0.0,  384.0, 12, 2, 75.0,  300.0, 9, 2000000000),
    ("Elevator", "全 All",     False, 0.0,  250.0,  0, 1, 125.0, 600.0, 0,        400),
    ("Warehouse","全 All",     False, 0.0,  400.0,  0, 2, 0.25,   1.0, 3,        400),
]

# ---------- 表2: 升级线 ----------
# 经营体 -> [(Cost, CostExp%, ProfitValue, LevelReq, isSpeed)]
UP = {
 "Shaft0":   [(250,3,3,25),(20,12,3,50),(2,18,3,100),(25,21,3,150),(10,24,3,200),
              (5,42,0.5,250),(250,45,3,300),(1,54,3,350),(10,75,3,400),(50,90,3,500)],
 "Shaft1":   [(500,3,3,25),(50,12,3,50),(5,18,3,100),(50,21,3,150),(1,27,3,200),
              (25,42,0.5,250),(500,45,3,300),(1,60,3,350),(100,75,3,400),(100,90,3,500)],
 "Shaft2":   [(1,6,3,25),(100,12,3,50),(7,18,3,100),(100,21,3,150),(25,27,3,200),
              (50,42,0.5,250),(750,45,3,300),(10,60,3,350),(1,78,3,400),(250,90,3,500)],
 "Shaft3":   [(5,6,3,25),(500,12,3,50),(10,18,3,100),(200,21,3,150),(100,27,3,200),
              (100,42,0.5,250),(1,48,3,300),(100,60,3,350),(10,78,3,400),(500,90,3,500)],
 "Shaft4":   [(10,6,3,25),(1,15,3,50),(35,18,3,100),(300,21,3,150),(250,27,3,200),
              (250,42,0.5,250),(5,48,3,300),(1,66,3,350),(100,78,3,400),(250,93,3,500)],
 "Shaft5":   [(25,6,3,25),(2,15,3,50),(50,18,3,100),(400,21,3,150),(500,27,3,200),
              (500,42,0.5,250),(15,48,3,300),(10,66,3,350),(1,84,3,400),(5,93,3,500)],
 "Shaft6":   [(500,6,3,25),(5,15,3,50),(75,18,3,100),(500,21,3,150),(1,30,3,200),
              (1,45,0.5,250),(50,48,3,300),(100,66,3,350),(3,87,3,400),(10,93,3,500)],
 "Shaft7":   [(10,9,3,25),(10,15,3,50),(100,18,3,100),(600,21,3,150),(5,30,3,200),
              (5,45,0.5,250),(100,48,3,300),(1,72,3,350),(25,90,3,400),(500,93,3,500)],
 "Shaft8":   [(50,9,3,25),(20,15,3,50),(200,18,3,100),(700,21,3,150),(25,30,3,200),
              (10,45,0.5,250),(250,48,3,300),(10,72,3,350),(5,90,3,400),(2,96,3,500)],
 "Elevator": [(250,9,3,25),(50,15,3,50),(500,18,3,100),(800,21,3,150),(50,30,3,200),
              (25,45,0.5,250),(500,48,3,300),(100,72,3,350),(25,90,3,400),(11,96,3,500)],
 "Warehouse":[(1,12,3,25),(100,15,3,50),(1,21,3,100),(900,21,3,150),(1,42,3,200),
              (100,45,0.5,250),(1,51,3,300),(50,75,3,350),(66,96,3,400)],
}
PRODUCT = {m[0]: m[1] for m in MS}

GLOBAL = [
    ("MinePriceCoef",       1.16, "矿业经营体复购涨价系数（每多买一个 ×1.16）"),
    ("OtherPriceCoef",      1.20, "电梯/仓库复购涨价系数"),
    ("MineProductCoef",     1.07, "矿业产出物价值随等级上涨系数（+7%/级）"),
    ("OtherProductCoef",    1.30, "电梯/仓库产出物价值随等级上涨系数（+30%/级）"),
    ("ManagerSkillDuration",  30, "经理技能持续秒数"),
    ("ManagerCooldownSkill", 300, "经理技能冷却秒数 → 占空比 10%"),
    ("InvestorProfit",      0.02, "投资人分红 2%"),
]

# ---------- 样式 ----------
H_FILL   = PatternFill("solid", fgColor="2F5597")
H_FONT   = Font(bold=True, color="FFFFFF", size=10)
T_FONT   = Font(bold=True, size=13, color="1F3864")
SUB_FILL = PatternFill("solid", fgColor="D9E2F3")
WARN_FILL= PatternFill("solid", fgColor="FCE4D6")
OK_FILL  = PatternFill("solid", fgColor="E2EFDA")
BAR_FILL = PatternFill("solid", fgColor="FFF2CC")
THIN = Side(style="thin", color="BFBFBF")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
NUM = '#,##0.####'
INT = '#,##0'

def header(ws, row, labels, widths=None):
    for i, lab in enumerate(labels, start=1):
        c = ws.cell(row=row, column=i, value=lab)
        c.fill, c.font, c.border = H_FILL, H_FONT, BORDER
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    ws.row_dimensions[row].height = 32
    if widths:
        for i, w in enumerate(widths, start=1):
            ws.column_dimensions[get_column_letter(i)].width = w

def title(ws, text, note=None):
    ws["A1"] = text
    ws["A1"].font = T_FONT
    if note:
        ws["A2"] = note
        ws["A2"].font = Font(size=9, italic=True, color="808080")

wb = Workbook()

# ================= Sheet 1: 说明 =================
ws = wb.active
ws.title = "0-说明"
ws.column_dimensions["A"].width = 22
ws.column_dimensions["B"].width = 118
ws["A1"] = "放置游戏 Mineshaft 经济配置表 — 解码与分析"
ws["A1"].font = Font(bold=True, size=15, color="1F3864")

r = 3
blocks = [
    ("数据来源", "JS 压缩后的配置片段。`0x` 十六进制是 terser 数字压缩，不是加密；`!0x1`=false、`!0x0`=true。全部数值已无损还原。"),
    ("⚠ 可疑项", "表2 的 Cost 列被打乱/随机化：① Shaft0 中 Cost[5]=5<Cost[4]=10，Shaft1 中 Cost[4]=1<Cost[5]=25，任何统一置换都无法同时排序 → 乱序是逐经营体独立的；② 全是人工圆整数；③ 同表 CostExp/LevelReq 严格单调（仅 Warehouse 第3/4行并列21）。"),
    ("⚠ 处理建议", "用干净的 CostExp 列建模，Cost 视作 ±1 个数量级噪声。总花费 = Cost × ((1+CostExp/100)^10 − 1)/(CostExp/100)。"),
    ("★ 硬不变量", "9 个矿井 + 仓库的 InitCapacity ÷ MiningSpeed 精确等于 4，电梯 = 4.8。说明容量与速度是同一产出量的两半（沿 1:4 对角线切分），三档矿的差异是观感性的，真正区分经营体的是 BaseCost 与 CapacityExp。"),
    ("★ 隐藏公式", "门费 BarrierPrice = BaseCost × 5%：0.6 = 12×0.05，48 = 960×0.05，倍率一致（80× = 960/12 = 48/0.6）。门只挂在每个产品 T1 上，是入场券。"),
    ("★ 复利阶梯", "CapacityExp 按产品档位 +3 个百分点递增（煤 0/3/3 → 金 6/6/6 → 钻 9/9/9）。cap_n = InitCap×(1+r)^n，n=100 时钻≈煤的 288 倍 —— 这是后期必须迁到钻石层的经济引擎。"),
    ("★ ROI 衰减", "单次升级边际回本 = (1+ProfitValue/100)/(1+CostExp/100)。全表仅 Shaft0/Shaft1 第1条线 CostExp=3% 刚好打平可无限刷，其余 6%~96% 均为有限最优投资，42%+ 实质是墙。"),
    ("★ 节奏爆点", "第 6 条升级线在全部 11 个经营体里都是 Speed/ProfitValue=0.5，且 LevelReq 统一锁 250 级 → 全矿井同时解锁提速的集体冲刺节点。"),
    ("★ 抗通胀资产", "电梯/仓库是全表唯一 CostExp=0（价格恒定不膨胀），但 OtherProductCoef=1.3 比矿业 MineProductCoef=1.07 高 4.3 倍产出成长，电梯吞吐比 4.8 也是全表最高 → 挂机稳定器 / 后期印钞机。"),
    ("★ 心理定价", "经理价用了 22,222,222 / 111,111,111 / 2,000,000,000，重复数字制造“这价格很整很值”的锚点。"),
    ("待确认 ①", "产能公式是 容量×速度 还是 容量÷速度。Speed 升级 +50%：除法解释下提速反而使产能 ÷1.5（陷阱），乘法解释下对称合理。两种解释都自洽，需看代码。"),
    ("待确认 ②", "MinePriceCoef 1.16 与 CostExp 的关系：是“全局 16% + 该经营体额外涨价”，还是两套独立系统（复购 vs 升级）。"),
    ("字段单位", "CostExp / CapacityExp / ProfitValue 均为百分数（整数存储，如 3 表示 3%）。ManagerSkillDuration、ManagerCooldownSkill 单位为秒。"),
]
for k, v in blocks:
    ws.cell(row=r, column=1, value=k).font = Font(bold=True, size=10)
    ws.cell(row=r, column=1).fill = SUB_FILL
    ws.cell(row=r, column=1).border = BORDER
    ws.cell(row=r, column=1).alignment = Alignment(vertical="top")
    c = ws.cell(row=r, column=2, value=v)
    c.alignment = Alignment(wrap_text=True, vertical="top")
    ws.row_dimensions[r].height = 15 + 13 * (len(v) // 58)
    if k.startswith("⚠"):
        ws.cell(row=r, column=1).fill = WARN_FILL
    r += 1

# ================= Sheet 2: 经营体定义 =================
ws = wb.create_sheet("1-经营体定义")
title(ws, "表1 · 经营体定义（数值已解码）", "派生列 J/Q/R/S/T 为 Excel 活公式，可直接改 E/F/L 观察变化")
hdr = ["Id", "产物", "Barrier", "BarrierPrice\n门费", "BaseCost\n基础价", "CostExp %\n涨价%",
       "WalkSpeed", "MiningSpeed\n速度", "InitCapacity\n容量", "容量÷速度", "容量×速度",
       "CapacityExp %\n容量成长%", "ManagerPrice\n经理价", "门费÷基础价", "经理价÷基础价",
       "复购50次总花费", "复购200次总花费", "200次单位成本"]
header(ws, 3, hdr, [11, 11, 9, 11, 11, 10, 10, 11, 12, 10, 11, 12, 14, 11, 13, 14, 15, 14])
r = 4
for (bid, prod, bar, bp, bc, ce, walk, sp, cap, cx, mg) in MS:
    ws.cell(row=r, column=1, value=bid)
    ws.cell(row=r, column=2, value=prod)
    ws.cell(row=r, column=3, value="是" if bar else "")
    ws.cell(row=r, column=4, value=bp).number_format = NUM
    ws.cell(row=r, column=5, value=bc).number_format = NUM
    ws.cell(row=r, column=6, value=ce).number_format = '0"%"'
    ws.cell(row=r, column=7, value=walk)
    ws.cell(row=r, column=8, value=sp).number_format = NUM
    ws.cell(row=r, column=9, value=cap).number_format = NUM
    ws.cell(row=r, column=10, value=f"=IF(H{r}=0,\"\",I{r}/H{r})").number_format = NUM
    ws.cell(row=r, column=11, value=f"=I{r}*H{r}").number_format = NUM
    ws.cell(row=r, column=12, value=cx).number_format = '0"%"'
    ws.cell(row=r, column=13, value=mg).number_format = INT
    ws.cell(row=r, column=14, value=f'=IF(E{r}=0,"",D{r}/E{r})').number_format = '0.00%'
    ws.cell(row=r, column=15, value=f"=M{r}/E{r}").number_format = NUM
    ws.cell(row=r, column=16,
            value=f"=IF(F{r}=0,E{r}*50,E{r}*((1+F{r}/100)^50-1)/(F{r}/100))").number_format = NUM
    ws.cell(row=r, column=17,
            value=f"=IF(F{r}=0,E{r}*200,E{r}*((1+F{r}/100)^200-1)/(F{r}/100))").number_format = NUM
    ws.cell(row=r, column=18, value=f"=Q{r}/200").number_format = NUM
    for col in range(1, 19):
        ws.cell(row=r, column=col).border = BORDER
    if bar:
        ws.cell(row=r, column=3).fill = BAR_FILL
        ws.cell(row=r, column=4).fill = BAR_FILL
    ws.cell(row=r, column=14).fill = OK_FILL
    r += 1
ws.freeze_panes = "C4"
ws.auto_filter.ref = f"A3:R{r-1}"

# ================= Sheet 3: 升级线明细 =================
ws = wb.create_sheet("2-升级线明细")
title(ws, "表2 · 升级线明细（Cost 列 ⚠ 已被打乱，排序时勿用）",
      "I/J 列为活公式：I=买满10次总花费，J=边际回本倍数（>1 值得无限刷，<1 有最优投入量）")
header(ws, 3, ["经营体", "产物", "行号", "Cost ⚠打乱", "CostExp %", "ProfitType",
               "ProfitValue", "LevelReq", "买满10次总花费", "边际回本倍数", "备注"],
       [11, 11, 7, 12, 11, 13, 12, 10, 15, 13, 26])
r = 4
for bid in [m[0] for m in MS]:
    for i, (cost, ce, pv, lreq) in enumerate(UP[bid]):
        speed = (pv == 0.5)
        vals = [bid, PRODUCT[bid], i, cost, ce,
                "Speed" if speed else bid, pv, lreq]
        for j, v in enumerate(vals, start=1):
            c = ws.cell(row=r, column=j, value=v)
            c.border = BORDER
        ws.cell(row=r, column=4).fill = WARN_FILL
        ws.cell(row=r, column=5).number_format = '0"%"'
        ws.cell(row=r, column=7).number_format = '0"%"'
        ws.cell(row=r, column=8).number_format = INT
        ws.cell(row=r, column=9,
                value=f"=IF(E{r}=0,D{r}*10,D{r}*((1+E{r}/100)^10-1)/(E{r}/100))").number_format = NUM
        ws.cell(row=r, column=10, value=f"=(1+G{r}/100)/(1+E{r}/100)").number_format = '0.000'
        note = "统一提速节点（锁250级）" if speed else ("ROI 打平可无限刷" if ce == 3 else "")
        ws.cell(row=r, column=11, value=note).border = BORDER
        if ce == 3:
            ws.cell(row=r, column=10).fill = OK_FILL
        if speed:
            for col in (1, 2, 6, 7, 11):
                ws.cell(row=r, column=col).fill = BAR_FILL
        r += 1
ws.freeze_panes = "C4"
ws.auto_filter.ref = f"A3:K{r-1}"

# ================= Sheet 4: 矩阵对照 =================
ws = wb.create_sheet("3-矩阵对照")
title(ws, "表2 · 三列矩阵对照（CostExp / LevelReq 可靠，Cost 不可靠）")
ids = [m[0] for m in MS]
blocks4 = [
    ("A. CostExp %（涨价率，可靠 · 全表单调递增）", 1, True),
    ("B. LevelReq（等级门槛，可靠 · 10 档 25→500）", 2, True),
    ("C. Cost（⚠ 已打乱/随机化，不可用于排序）", 0, False),
]
r = 3
for name, idx, ok in blocks4:
    ws.cell(row=r, column=1, value=name).font = Font(bold=True, size=11, color="1F3864")
    r += 1
    header(ws, r, ["经营体", "产物"] + [f"第{i}档" for i in range(10)],
           [11, 11] + [9] * 10)
    r += 1
    for bid in ids:
        ws.cell(row=r, column=1, value=bid).border = BORDER
        ws.cell(row=r, column=2, value=PRODUCT[bid]).border = BORDER
        rows = UP[bid]
        for i in range(10):
            c = ws.cell(row=r, column=3 + i,
                        value=(rows[i][idx] if i < len(rows) else None))
            c.border = BORDER
            c.alignment = Alignment(horizontal="center")
            c.number_format = INT
            if not ok:
                c.fill = WARN_FILL
        r += 1
    r += 2

# ================= Sheet 5: 经济分析 =================
ws = wb.create_sheet("4-经济分析")
title(ws, "经济结构分析", "所有数字为公式计算，改表1的 CapacityExp 即可重算")
r = 3
ws.cell(row=r, column=1, value="① 容量复利：cap_n = InitCap × (1+r)^n").font = Font(bold=True, size=11, color="1F3864")
r += 1
header(ws, r, ["升级次数 n", "煤 r=3%", "金 r=6%", "钻 r=9%", "金 ÷ 煤", "钻 ÷ 煤", "钻 ÷ 煤 (n=1)"],
       [12, 14, 14, 14, 12, 12, 15])
r += 1
for n in (10, 25, 50, 100, 200, 500, 1000):
    ws.cell(row=r, column=1, value=n).border = BORDER
    ws.cell(row=r, column=2, value=f"=(1+0.03)^{n}").number_format = NUM
    ws.cell(row=r, column=3, value=f"=(1+0.06)^{n}").number_format = NUM
    ws.cell(row=r, column=4, value=f"=(1+0.09)^{n}").number_format = NUM
    ws.cell(row=r, column=5, value=f"=C{r}/B{r}").number_format = NUM
    ws.cell(row=r, column=6, value=f"=D{r}/B{r}").number_format = NUM
    ws.cell(row=r, column=7, value="=D{}/B{}".format(r, r)).number_format = NUM
    for col in range(1, 8):
        ws.cell(row=r, column=col).border = BORDER
    r += 1
r += 2

ws.cell(row=r, column=1, value="② 单位基础产出成本（两种产能口径对照）").font = Font(bold=True, size=11, color="1F3864")
r += 1
header(ws, r, ["经营体", "产物", "基础价", "口径A: 容量÷速度", "口径A 成本/单位",
               "口径B: 容量×速度", "口径B 成本/单位"], [11, 11, 11, 16, 16, 16, 16])
r += 1
for (bid, prod, bar, bp, bc, ce, walk, sp, cap, cx, mg) in MS:
    ws.cell(row=r, column=1, value=bid).border = BORDER
    ws.cell(row=r, column=2, value=prod).border = BORDER
    ws.cell(row=r, column=3, value=bc).number_format = NUM
    ws.cell(row=r, column=4, value=f"={cap}/{sp}").number_format = NUM
    ws.cell(row=r, column=5, value=f"=C{r}/D{r}").number_format = '0.000000'
    ws.cell(row=r, column=6, value=f"={cap}*{sp}").number_format = NUM
    ws.cell(row=r, column=7, value=f"=C{r}/F{r}").number_format = '0.000000'
    for col in range(3, 8):
        ws.cell(row=r, column=col).border = BORDER
    r += 1
r += 2

ws.cell(row=r, column=1, value="③ 门费公式验证：BarrierPrice = BaseCost × 5%").font = Font(bold=True, size=11, color="1F3864")
r += 1
header(ws, r, ["经营体", "门费", "基础价", "比值", "验证"], [11, 11, 11, 11, 16])
r += 1
for (bid, prod, bar, bp, bc, *_ ) in MS:
    if not bar:
        continue
    ws.cell(row=r, column=1, value=bid).border = BORDER
    ws.cell(row=r, column=2, value=bp).number_format = NUM
    ws.cell(row=r, column=3, value=bc).number_format = NUM
    ws.cell(row=r, column=4, value=f"=B{r}/C{r}").number_format = '0.00%'
    ws.cell(row=r, column=5, value=f'=IF(ABS(B{r}/C{r}-0.05)<0.0001,"✓ 等于 5%","✗")')
    for col in range(2, 6):
        ws.cell(row=r, column=col).border = BORDER
    ws.cell(row=r, column=5).fill = OK_FILL
    r += 1
r += 2

ws.cell(row=r, column=1, value="④ 经理价格阶梯（心理定价）").font = Font(bold=True, size=11, color="1F3864")
r += 1
header(ws, r, ["经营体", "产物", "经理价", "基础价", "倍数", "技能时长s", "冷却s", "占空比"],
       [11, 11, 15, 11, 12, 11, 10, 10])
r += 1
for (bid, prod, bar, bp, bc, *_rest) in MS:
    mg = _rest[-1]
    ws.cell(row=r, column=1, value=bid).border = BORDER
    ws.cell(row=r, column=2, value=prod).border = BORDER
    ws.cell(row=r, column=3, value=mg).number_format = INT
    ws.cell(row=r, column=4, value=bc).number_format = NUM
    ws.cell(row=r, column=5, value=f"=C{r}/D{r}").number_format = NUM
    ws.cell(row=r, column=6, value=30)
    ws.cell(row=r, column=7, value=300)
    ws.cell(row=r, column=8, value="=F{}/G{}".format(r, r)).number_format = '0.0%'
    for col in range(3, 9):
        ws.cell(row=r, column=col).border = BORDER
    r += 1

# ================= Sheet 6: 全局系数 =================
ws = wb.create_sheet("5-全局系数")
title(ws, "全局系数", "")
header(ws, 3, ["名称", "值", "推测作用"], [24, 12, 74])
r = 4
for k, v, d in GLOBAL:
    ws.cell(row=r, column=1, value=k).font = Font(bold=True)
    ws.cell(row=r, column=2, value=v).number_format = NUM
    ws.cell(row=r, column=3, value=d)
    for col in range(1, 4):
        ws.cell(row=r, column=col).border = BORDER
    r += 1

wb.save(OUT)
print(f"OK -> {OUT}")
print("sheets:", wb.sheetnames)