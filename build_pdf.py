"""Generate a polished PDF tutorial for Claude Code registration + KYC."""

from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import cm, mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    BaseDocTemplate,
    Frame,
    KeepTogether,
    PageBreak,
    PageTemplate,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

# ---------------------------------------------------------------------------
# Fonts: register a CJK-capable TTF so Chinese renders correctly.
# ---------------------------------------------------------------------------
pdfmetrics.registerFont(TTFont("SimHei", r"C:\Windows\Fonts\simhei.ttf"))
pdfmetrics.registerFont(TTFont("SimSun", r"C:\Windows\Fonts\simsun.ttc", subfontIndex=0))
pdfmetrics.registerFont(TTFont("Consolas", r"C:\Windows\Fonts\consola.ttf"))

CJK = "SimHei"
MONO = "Consolas"

# ---------------------------------------------------------------------------
# Styles
# ---------------------------------------------------------------------------
styles = getSampleStyleSheet()

TITLE = ParagraphStyle(
    "TitleZh",
    parent=styles["Title"],
    fontName=CJK,
    fontSize=26,
    leading=34,
    textColor=colors.HexColor("#1a1a2e"),
    alignment=TA_LEFT,
    spaceAfter=6,
)

SUBTITLE = ParagraphStyle(
    "SubtitleZh",
    parent=styles["Normal"],
    fontName=CJK,
    fontSize=12,
    leading=18,
    textColor=colors.HexColor("#666666"),
    spaceAfter=20,
)

H1 = ParagraphStyle(
    "H1Zh",
    parent=styles["Heading1"],
    fontName=CJK,
    fontSize=20,
    leading=28,
    textColor=colors.HexColor("#0f3460"),
    spaceBefore=18,
    spaceAfter=10,
    borderPadding=(4, 0, 4, 0),
)

H2 = ParagraphStyle(
    "H2Zh",
    parent=styles["Heading2"],
    fontName=CJK,
    fontSize=16,
    leading=22,
    textColor=colors.HexColor("#16213e"),
    spaceBefore=14,
    spaceAfter=8,
)

H3 = ParagraphStyle(
    "H3Zh",
    parent=styles["Heading3"],
    fontName=CJK,
    fontSize=13,
    leading=19,
    textColor=colors.HexColor("#0f3460"),
    spaceBefore=10,
    spaceAfter=6,
)

BODY = ParagraphStyle(
    "BodyZh",
    parent=styles["BodyText"],
    fontName=CJK,
    fontSize=10.5,
    leading=17,
    textColor=colors.HexColor("#2c2c2c"),
    spaceAfter=6,
    alignment=TA_LEFT,
)

LIST = ParagraphStyle(
    "ListZh",
    parent=BODY,
    leftIndent=18,
    bulletIndent=6,
    spaceAfter=2,
)

CODE = ParagraphStyle(
    "CodeZh",
    parent=BODY,
    fontName=MONO,
    fontSize=9,
    leading=13,
    textColor=colors.HexColor("#0b3d2e"),
    backColor=colors.HexColor("#f4f4f4"),
    borderPadding=(4, 6, 4, 6),
    leftIndent=4,
    spaceBefore=4,
    spaceAfter=4,
)

NOTE = ParagraphStyle(
    "NoteZh",
    parent=BODY,
    fontName=CJK,
    fontSize=10,
    leading=16,
    textColor=colors.HexColor("#5b3700"),
    backColor=colors.HexColor("#fff8e1"),
    borderPadding=(8, 8, 8, 8),
    leftIndent=0,
    spaceBefore=6,
    spaceAfter=10,
)

WARN = ParagraphStyle(
    "WarnZh",
    parent=NOTE,
    textColor=colors.HexColor("#7a1f1f"),
    backColor=colors.HexColor("#fdecec"),
)

TIP = ParagraphStyle(
    "TipZh",
    parent=NOTE,
    textColor=colors.HexColor("#0f5132"),
    backColor=colors.HexColor("#e8f5ee"),
)

FOOTER = ParagraphStyle(
    "FooterZh",
    parent=BODY,
    fontSize=8,
    textColor=colors.HexColor("#888888"),
    alignment=TA_LEFT,
)

# ---------------------------------------------------------------------------
# Page layout: header line + footer with page number
# ---------------------------------------------------------------------------
PAGE_W, PAGE_H = A4
LEFT, RIGHT = 18 * mm, 18 * mm
TOP, BOTTOM = 22 * mm, 20 * mm


def _on_page(canvas, doc):
    canvas.saveState()
    # Header line
    canvas.setStrokeColor(colors.HexColor("#0f3460"))
    canvas.setLineWidth(0.6)
    canvas.line(LEFT, PAGE_H - 14 * mm, PAGE_W - RIGHT, PAGE_H - 14 * mm)
    canvas.setFont(CJK, 9)
    canvas.setFillColor(colors.HexColor("#666666"))
    canvas.drawString(LEFT, PAGE_H - 12 * mm, "Claude Code 注册 + 实名认证 完整傻瓜教程")
    canvas.drawRightString(
        PAGE_W - RIGHT,
        PAGE_H - 12 * mm,
        "v2026.10",
    )
    # Footer
    canvas.setLineWidth(0.4)
    canvas.line(LEFT, BOTTOM - 4 * mm, PAGE_W - RIGHT, BOTTOM - 4 * mm)
    canvas.setFont(CJK, 8)
    canvas.setFillColor(colors.HexColor("#888888"))
    canvas.drawString(LEFT, BOTTOM - 8 * mm, "仅供个人学习使用 · Anthropic 政策以官方为准")
    canvas.drawRightString(
        PAGE_W - RIGHT,
        BOTTOM - 8 * mm,
        f"第 {doc.page} 页",
    )
    canvas.restoreState()


def build():
    out_path = Path(r"D:\soft\checkGPRobot\.spyproject\Claude-Code-注册教程.pdf")
    doc = SimpleDocTemplate(
        str(out_path),
        pagesize=A4,
        leftMargin=LEFT,
        rightMargin=RIGHT,
        topMargin=TOP,
        bottomMargin=BOTTOM,
        title="Claude Code 注册 + 实名认证 完整傻瓜教程",
        author="CheckGPRobot",
    )

    story = []

    # ----- Cover-ish top -----
    story.append(Paragraph("Claude Code 注册 + 实名认证", TITLE))
    story.append(Paragraph("完整傻瓜教程（2026 版）", SUBTITLE))

    story.append(_info_table())
    story.append(Spacer(1, 6 * mm))

    # ----- 重要前置须知 -----
    story.append(_warnbox(
        "⚠️ 重要前置须知",
        [
            "Anthropic 官方不直接服务中国大陆，注册页面会自动屏蔽中国 IP 和 +86 手机号，必须挂 VPN / 代理到海外节点。",
            "2026 年 4 月起，Anthropic 在 Claude Pro / Max 订阅、敏感功能、新注册账号等场景引入 KYC 实名认证。",
            "注册账号、绑手机号、绑卡、扣订阅费是 4 件分开的事，别混淆。",
            "实名认证由第三方 Persona Identities 处理，Anthropic 自己不存储你的证件图。",
        ],
        WARN,
    ))

    # ----- 阶段 1 -----
    story.append(Paragraph("阶段 1 · 环境准备", H1))
    story.append(Paragraph("在开始注册前，请先把以下 5 项准备齐全。", BODY))

    story.append(Paragraph("1.1 海外网络环境", H3))
    story.append(_table(
        ["推荐节点", "美国、日本、新加坡、英国、德国、泰国"],
        ["不可用", "中国大陆 IP（含香港节点不稳定）"],
        ["测试方法", "浏览器打开 https://claude.ai，能看到登录页就 OK"],
        header_bg=colors.HexColor("#eef2ff"),
    ))
    story.append(Paragraph("1.2 海外邮箱（必须）", H3))
    story.append(Paragraph(
        "任选其一即可（推荐 Gmail）：Gmail（首选）、Outlook / Hotmail、ProtonMail、苹果账号邮箱（如果走 Apple 登录）。",
        BODY,
    ))

    story.append(Paragraph("1.3 海外手机号（必须）", H3))
    story.append(Paragraph("+86 一律被拒。推荐使用 SMS 接码平台或虚拟号：", BODY))
    story.append(Paragraph("• <b>接码平台</b>：sms-activate.org、smspool.net、5sim.net 等", LIST))
    story.append(Paragraph("　- 国家选 US / UK / DE 等", LIST))
    story.append(Paragraph("　- 服务商选 Claude / Anthropic", LIST))
    story.append(Paragraph("　- 费用约 0.5~3 美元/次", LIST))
    story.append(Paragraph("• <b>实体海外 SIM</b>：如果你有海外朋友 / 留学人员，最稳", LIST))

    story.append(Paragraph("1.4 支付方式（订阅时用）", H3))
    story.append(Paragraph(
        "国际信用卡（Visa / Mastercard / Amex）、Apple Pay（绑外区 Apple ID 时用）。"
        "暂不支持中国大陆发行的银联单标卡。",
        BODY,
    ))

    story.append(Paragraph("1.5 实名认证证件（KYC 用）", H3))
    story.append(_table(
        ["证件", "是否可用"],
        ["护照（最推荐）", "✅ 成功率最高"],
        ["港澳通行证", "✅ 可用"],
        ["台湾居民来往大陆通行证", "✅ 可用"],
        ["海外驾照 / 海外身份证", "✅ 可用"],
        ["中国大陆身份证", "❌ 不接受"],
        ["社保卡、银行卡、学生证", "❌ 不接受"],
    ))
    story.append(Paragraph(
        "另外准备一台有前置摄像头的设备（手机或本子摄像头都行），KYC 时需要活体自拍。",
        BODY,
    ))

    # ----- 阶段 2 -----
    story.append(Paragraph("阶段 2 · 注册 Claude 账号", H1))
    story.append(Paragraph("路径 A · Claude.ai 订阅账号（推荐给个人用户）", H2))
    story.append(_numbered(
        [
            "浏览器打开 https://claude.ai",
            "点 Sign Up → 选择登录方式（Continue with Google 最简单，或 Continue with Email 用 Gmail）",
            "邮箱验证：登录邮箱查收 6 位验证码，回到页面输入",
            "手机号验证：区号选美国 (+1) 或其它海外国家，输入接码平台拿到的号码，等 SMS 验证码（通常 1~3 分钟），输入 6 位验证码",
            "基础资料填写（昵称、是否年满 18 岁等）",
            "进入 Free 版主界面 — ✅ 账号创建完成，但此时只是 Free 版，需要订阅才能用 Claude Code。",
        ]
    ))

    story.append(Paragraph("路径 B · Anthropic Console API 账号（开发者按 token 付费）", H2))
    story.append(_numbered(
        [
            "打开 https://console.anthropic.com",
            "点 Sign Up → 用 Google 或邮箱注册",
            "同样要过手机号验证",
            "进入控制台 → Settings → Billing，充值最少 $5 起，绑定信用卡（账单地址需海外地址，可用 Google Maps 查一个真实地址）",
            "Settings → API Keys → Create Key，复制保存 sk-ant-... 开头的 key（只显示一次）",
            "✅ API 账号完成，用这个 key 登录 Claude Code。",
        ]
    ))

    # ----- 阶段 3 -----
    story.append(Paragraph("阶段 3 · 实名认证（KYC）", H1))
    story.append(_tipbox(
        "什么时候会被要求 KYC？",
        [
            "新账号、订阅 Pro/Max、触发风控、申请敏感功能等。",
            "处理方：第三方 Persona，通常 5 分钟内完成。",
        ],
    ))

    story.append(Paragraph("触发位置", H3))
    story.append(Paragraph("• 网页端：Settings → Account → Identity Verification", LIST))
    story.append(Paragraph("• 订阅时：付款完成后弹出", LIST))
    story.append(Paragraph("• 触发某些高级功能时：会主动提示", LIST))

    story.append(Paragraph("Step-by-Step 操作", H3))
    story.append(_numbered(
        [
            "进入认证页面后点击 Verify Identity → 跳转到 Persona 页面",
            "选择证件类型：Passport（护照，推荐）、Driver's License（驾照）、National ID（海外身份证 / 港澳台证件）",
            "选择签发国家 — 选中国大陆签发也可以，但用中国签发的证件 + 中国 IP 容易被风控，建议用海外签发的或护照",
            "上传证件：用手机或电脑摄像头实时拍摄证件（不要上传照片），确保四角完整、文字清晰、无反光遮挡；扫描件、复印件、截图都不接受",
            "活体自拍（最关键的一步）：点击 Take Selfie，按提示做出动作（点头、转头、眨眼），必须实时拍摄，不能用照片，需要前置摄像头",
            "等待审核：通常秒过（< 5 分钟），偶尔会进入人工审核（1~24 小时），审核结果会邮件通知",
        ]
    ))

    story.append(Paragraph("常见失败原因", H3))
    story.append(_table(
        ["失败现象", "解决办法"],
        ["证件反光模糊", "关闪光灯，找柔和均匀光源重拍"],
        ["提示 not a live selfie", "确认用的是实时摄像头，没用相册图片"],
        ["提示 document type not supported", "换护照（最稳）"],
        ["多次失败被锁", "等 24 小时再试，或联系 Anthropic 支持"],
        header_bg=colors.HexColor("#fff4f4"),
    ))

    story.append(_tipbox(
        "隐私说明",
        [
            "证件图由 Persona 存储，Anthropic 不持有；数据加密传输存储，不会用于训练模型。",
        ],
    ))

    # ----- 阶段 4 -----
    story.append(Paragraph("阶段 4 · 订阅 Pro / Max（用 Claude Code 必备）", H1))
    story.append(_notebox(
        "Claude Code 最低门槛是 Pro（$20/月），Free 不支持。",
        [],
    ))

    story.append(Paragraph("Step 1：登录 claude.ai → Upgrade Plan", H3))
    story.append(Paragraph("Step 2：选套餐", H3))
    story.append(_table(
        ["套餐", "价格", "适合"],
        ["Pro", "$20/月", "个人轻度使用，Claude Code 够用"],
        ["Max 5x", "$100/月", "重度用户"],
        ["Max 20x", "$200/月", "团队 / 重度 agent"],
        ["Team", "$25/人/月", "团队协作"],
    ))
    story.append(Paragraph("Step 3：填支付信息 — 信用卡号、CVV、过期日、账单地址（海外地址，可虚拟）", H3))
    story.append(Paragraph("Step 4：扣款成功 → 立即生效", H3))

    # ----- 阶段 5 -----
    story.append(Paragraph("阶段 5 · 安装 Claude Code（CLI）", H1))
    story.append(Paragraph("前置：Node.js ≥ 18（https://nodejs.org/）", BODY))

    story.append(Paragraph("5.1 安装", H3))
    story.append(Paragraph("Windows (PowerShell / winget)：", BODY))
    story.append(Paragraph("winget install Anthropic.ClaudeCode", CODE))
    story.append(Paragraph("macOS / Linux：", BODY))
    story.append(Paragraph("curl -fsSL https://claude.ai/install.sh | sh", CODE))
    story.append(Paragraph("# 或用 npm", CODE))
    story.append(Paragraph("npm install -g @anthropic-ai/claude-code", CODE))

    story.append(Paragraph("5.2 启动登录", H3))
    story.append(Paragraph("claude", CODE))
    story.append(Paragraph(
        "首次运行会提示选择登录方式：Claude Pro/Max/Team account（浏览器弹窗授权，推荐）、"
        "Anthropic Console account（粘贴 sk-ant-... key）、Amazon Bedrock / Google Cloud / Azure（配云厂商 key，企业用）。",
        BODY,
    ))

    story.append(Paragraph("5.3 验证安装成功", H3))
    story.append(Paragraph("claude --version", CODE))
    story.append(Paragraph("# 应输出版本号，例如 1.0.x", CODE))
    story.append(Paragraph("输入 hello 测试回话。", BODY))

    # ----- 阶段 6 -----
    story.append(Paragraph("阶段 6 · 网络保活（最容易被忽视的环节）", H1))
    story.append(Paragraph(
        "Claude Code 调用 API 时也走海外，不挂代理 = 完全用不了。",
        BODY,
    ))
    story.append(Paragraph("推荐配置", H3))
    story.append(Paragraph("• 全局模式：所有流量都走代理（最稳）", LIST))
    story.append(Paragraph("• 规则模式：只让 api.anthropic.com、claude.ai、*.anthropic.com 走代理", LIST))
    story.append(Paragraph("测试方法", H3))
    story.append(Paragraph("curl -I https://api.anthropic.com", CODE))
    story.append(Paragraph("# 应返回 HTTP 200，否则就是没通", CODE))

    # ----- 踩坑清单 -----
    story.append(Paragraph("常见踩坑清单", H1))
    story.append(_table(
        ["坑", "原因", "解决"],
        ["收不到手机验证码", "+86 号码被拒", "换海外号"],
        ["提示 This service is not available in your region", "IP 在中国", "换海外节点"],
        ["付款被拒", "卡是银联单标", "换 Visa / Master / Amex"],
        ["KYC 反复失败", "用的是照片不是实时拍摄", "用前置摄像头重拍"],
        ["Claude Code 报 authentication_error", "没登录或 key 失效", "重新 claude login"],
        ["订阅成功但 Claude Code 用不了", "没切到 Pro 套餐", "检查 console.anthropic.com 的 plan"],
    ))

    # ----- 总结 -----
    story.append(Paragraph("一句话总结", H1))
    story.append(_tipbox(
        "海外节点 + Gmail + 海外手机号 + 护照 + Visa 卡 = 全部搞定",
        [
            "整个流程最贵的不是订阅（$20/月），而是海外手机号（$1~3）和稳定的代理节点。",
        ],
    ))

    # ----- 参考资料 -----
    story.append(Paragraph("参考资料", H1))
    refs = [
        "Claude 官方支持页 - 身份验证（中文）：https://support.claude.com/zh-CN/articles/14328960",
        "Claude Code 官方 Quickstart：https://code.claude.com/docs/en/quickstart",
        "Anthropic 引入 Persona 进行 ID 验证：https://idtechwire.com/anthropic-adds-id-verification-for-claude-capabilities-via-persona",
        "Anthropic 优先使用政府签发身份证件：https://www.tekedia.com/anthropic-prioritizes-government-issued-id-for-claude-for-new-signups-and-subscriptions",
        "掘金 - Claude Code 注册激活订阅教程：https://juejin.cn/post/7623024602585104436",
        "CSDN - 手把手用上官方 Claude Code：https://blog.csdn.net/delandwu/article/details/149519197",
    ]
    for r in refs:
        story.append(Paragraph(f"• {r}", LIST))

    # ----- 重要提醒 -----
    story.append(_warnbox(
        "重要提醒",
        [
            "Anthropic 服务条款和政策会持续更新，以上信息基于 2026 年 4~10 月的公开资料。",
            "注册前请以 https://claude.ai 和 https://support.claude.com 的最新页面为准。",
            "如果某一步卡住，提供错误截图或具体提示，便于定位问题。",
        ],
        WARN,
    ))

    # Build
    doc.build(story, onFirstPage=_on_page, onLaterPages=_on_page)
    print(f"PDF generated: {out_path}")
    print(f"Size: {out_path.stat().st_size / 1024:.1f} KB")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _table(*rows, header_bg=colors.HexColor("#eef2f4")):
    tbl = Table(rows, hAlign="LEFT", colWidths=None)
    tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), header_bg),
        ("FONTNAME", (0, 0), (-1, -1), CJK),
        ("FONTSIZE", (0, 0), (-1, -1), 9.5),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#c8c8c8")),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#0f3460")),
        ("FONTNAME", (0, 0), (-1, 0), CJK),
        ("FONTSIZE", (0, 0), (-1, 0), 10),
    ]))
    return tbl


def _info_table():
    rows = [
        ["适用对象", "中国大陆想使用 Claude Code 的个人开发者"],
        ["完成时间", "约 30~60 分钟（含手机验证、订阅、CLI 安装）"],
        ["最低开销", "$20/月（Pro 订阅）+ $1~3（手机号）/ 一次性"],
        ["必选网络", "海外节点（美国/日本/新加坡/英国/德国/泰国）"],
        ["必选证件", "护照（KYC 阶段使用）"],
        ["必选支付", "Visa / Master / Amex 信用卡"],
        ["文档版本", "v2026.10（基于 2026 年 4~10 月公开资料）"],
    ]
    tbl = Table(rows, hAlign="LEFT", colWidths=[35 * mm, None])
    tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#eef2ff")),
        ("FONTNAME", (0, 0), (-1, -1), CJK),
        ("FONTSIZE", (0, 0), (-1, -1), 10),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#c8c8c8")),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("TEXTCOLOR", (0, 0), (0, -1), colors.HexColor("#0f3460")),
    ]))
    return tbl


def _numbered(items):
    flows = []
    for i, it in enumerate(items, 1):
        flows.append(Paragraph(f"<b>{i}.</b>&nbsp;&nbsp;{it}", BODY))
    return KeepTogether(flows)


def _warnbox(title, items, style):
    body = f"<b>{title}</b><br/>" + "<br/>".join(f"• {x}" for x in items)
    return Paragraph(body, style)


def _tipbox(title, items):
    body = f"<b>💡 {title}</b><br/>" + "<br/>".join(f"• {x}" for x in items)
    return Paragraph(body, TIP)


def _notebox(title, items):
    body = f"<b>📌 {title}</b><br/>" + "<br/>".join(f"• {x}" for x in items)
    return Paragraph(body, NOTE)


if __name__ == "__main__":
    build()