import os
import re
import sys
import json
import glob
import time
import random
import smtplib
import datetime
import platform
from email.utils import parsedate_to_datetime
from email.mime.multipart import MIMEMultipart
from email.mime.base import MIMEBase
from email.mime.text import MIMEText
from email import encoders
from fpdf import FPDF
from fpdf.enums import XPos, YPos
import requests
from bs4 import BeautifulSoup

try:
    from google import genai as google_genai
    from google.genai import types as genai_types
    GEMINI_AVAILABLE = True
except ImportError:
    GEMINI_AVAILABLE = False

if sys.stdout.encoding and sys.stdout.encoding.lower() not in ("utf-8", "utf8"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# ── 환경변수 ───────────────────────────────────────────
GMAIL_ADDRESS = os.environ.get("GMAIL_ADDRESS")
GMAIL_APP_PW = os.environ.get("GMAIL_APP_PASSWORD")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
EMAIL_RECIPIENTS = os.environ.get("EMAIL_RECIPIENTS", "")
MANUAL_MAIL_TO_ENV = os.environ.get("MANUAL_MAIL_TO", "")

try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))
    GMAIL_ADDRESS = GMAIL_ADDRESS or os.getenv("GMAIL_ADDRESS")
    GMAIL_APP_PW = GMAIL_APP_PW or os.getenv("GMAIL_APP_PASSWORD")
    GEMINI_API_KEY = GEMINI_API_KEY or os.getenv("GEMINI_API_KEY")
    EMAIL_RECIPIENTS = EMAIL_RECIPIENTS or os.getenv("EMAIL_RECIPIENTS", "")
    MANUAL_MAIL_TO_ENV = MANUAL_MAIL_TO_ENV or os.getenv("MANUAL_MAIL_TO", "")
except ImportError:
    pass

OUTPUT_PDF = os.path.join(os.path.dirname(__file__), "JPN.pdf")
# N1/N0 문법・관용표현 반복 회피용 이력 (리포에 커밋되어 영속). 최근 창문만 남기는
# FIFO 큐 — 무엇을 "이미 배웠는지" 여부와 무관하게 최근 선정된 항목 자체를 기록한다.
STUDY_HISTORY_FILE = os.path.join(os.path.dirname(__file__), "study_history.json")
STUDY_HISTORY_WINDOW = 20
# 본문 문장 끝맺음 상투구(喫緊の課題である 등) 반복 회피용 — 최근 ENDING_PHRASE_WINDOW회 중
# ENDING_PHRASE_MIN_RUNS회 이상 등장한 끝맺음은 다음 생성에서 회피 지시한다.
ENDING_PHRASE_LEN = 8
ENDING_PHRASE_WINDOW = 10
ENDING_PHRASE_MIN_RUNS = 3
# 같은 뉴스 기사 재사용 방지용 — 최근 채택한 기사(제목·URL) 보관 개수 (평일 기준 약 1년 이상)
ARTICLE_HISTORY_WINDOW = 300
# 이보다 오래된 기사는 쓰지 않는다. 피드 갱신이 멈추면 같은 기사만 돌게 되므로 그 감지도 겸한다.
ARTICLE_MAX_AGE_DAYS = 7

# ── 수동 실행(workflow_dispatch) 전용 설정 ─────────────
# 아래 기능은 전부 수동 실행에서만 발동한다. 스케줄 실행은 기존 동작 그대로.
MANUAL_RUN = os.environ.get("MANUAL_RUN") == "1"
MANUAL_MAIL_TO = MANUAL_MAIL_TO_ENV  # 수동 실행 시 유일한 수신자 (secrets.MANUAL_MAIL_TO)

RUN_LOG = []  # 생성 로그 (파일로도 기록 → 알림 메일에 첨부)
RUN_LOG_FILE = os.path.join(os.path.dirname(__file__), "run_log.txt")
RUN_META_FILE = os.path.join(os.path.dirname(__file__), "run_meta.txt")  # 테스트 정보 블록

def _rlog(msg: str):
    """콘솔 출력 + 생성 로그 축적 + run_log.txt 기록.
    로그는 결과 알림 메일에서만 열람한다."""
    print(msg)
    RUN_LOG.append(str(msg))
    try:
        with open(RUN_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(str(msg) + "\n")
    except OSError:
        pass

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept-Language": "ja,en;q=0.9",
}

# N2 이상만 사용하는 NHK RSS
# (구 주소 www3.nhk.or.jp/rss/news/ 는 응답은 하지만 2026-08-09 이후 갱신이 멈췄다)
NHK_RSS_LIST = [
    "https://news.web.nhk/n-data/conf/na/rss/cat0.xml",
    "https://news.web.nhk/n-data/conf/na/rss/cat1.xml",
    "https://news.web.nhk/n-data/conf/na/rss/cat2.xml",
    "https://news.web.nhk/n-data/conf/na/rss/cat3.xml",
    "https://news.web.nhk/n-data/conf/na/rss/cat4.xml",
    "https://news.web.nhk/n-data/conf/na/rss/cat5.xml",
    "https://news.web.nhk/n-data/conf/na/rss/cat6.xml",
]

# Gemini 안전필터가 차단할 가능성 높은 키워드 (N2 이상 RSS용)
_BLOCK_KEYWORDS = [
    "死亡", "殺害", "殺人", "遺体", "事件", "逮捕", "容疑者", "被害",
    "自殺", "虐待", "暴行", "強盗", "爆発", "テロ", "戦争", "攻撃",
    "崩壊", "惨事", "惨殺", "銃撃", "刺殺", "溺死", "焼死",
    # 3) 대외적으로 잘 알려지지 않은 종교 관련 차단
    "宗教", "教団", "カルト", "新興宗教", "霊感", "布教", "信仰",
    "祈祷", "呪術", "占い", "スピリチュアル",
]

# ── 레벨 정의 ─────────────────────────────────────────
JPT_PLAN = ["JPT 300", "JPT 400", "JPT 500", "JPT 600", "JPT 700", "JPT 800", "JPT 900"]
# JLPT 주: 무표기 N1/N0(통상문서)과 (경어) 카테고리를 독립 항목으로 분리 — 7항목/7일
JLPT_PLAN = ["JLPT N4", "JLPT N3", "JLPT N2", "JLPT N1", "JLPT N0",
             "JLPT N1(경어)", "JLPT N0(경어)"]

# N2 이상은 RSS 사용, N3/N4는 주제 풀 사용
RSS_LEVELS = {"JLPT N2", "JLPT N1", "JLPT N0", "JPT 600", "JPT 700", "JPT 800", "JPT 900"}

# 경어 표현 적용 레벨 (N1/JPT800 포함)
KEIGO_LEVELS = {"JLPT N1", "JLPT N0", "JPT 800", "JPT 900"}

def _split_level(label: str) -> tuple:
    """'JLPT N1(경어)' → ('JLPT N1', True) / 'JLPT N1' → ('JLPT N1', False)"""
    if label.endswith("(경어)"):
        return label[:-len("(경어)")], True
    return label, False

# ── 다양화 시드 (프롬프트 고정화 방지) ─────────────────
# 초급: 서술 목적 × 마무리 방식
_SEED_N4_PURPOSE = [
    "今日あったことを時間の順に書く日記",
    "最近の楽しかった思い出を振り返る日記",
    "明日や週末の計画と楽しみを書く日記",
    "初めて経験したことについて書く日記",
    "小さな失敗と次にどうしたいかを書く日記",
]
_SEED_N4_ENDING = [
    "最後の文は次の予定や計画で終わること",
    "最後の文は学んだことや気づいたことで終わること",
    "最後の文は感謝の気持ちや感想で終わること",
    "最後の文は楽しみな気持ちや期待で終わること",
]
# 중급 (N3/JPT500): 장르(だ・である 유지 범위) × 관점
_SEED_N3_GENRE = [
    "身近な話題を扱う生活コラム",
    "地域の話題を伝える解説記事",
    "変化やトレンドを紹介する記事",
]
_SEED_MID_VIEW = [
    "良い点と問題点の両方を比較しながら書くこと",
    "以前と現在の変化を対比しながら書くこと",
    "読者への具体的な助言を中心に書くこと",
    "具体的な事例や場面を中心に書くこと",
]
# N2 이상: 장르 × 관점 (+ A/B 대립 의견문)
_AB_GENRE = "AB_OPPOSING"
_SEED_ADV_GENRE = [
    "事実を客観的に伝える解説記事",
    "背景や原因を掘り下げる分析記事",
    "業界や社会全体の動向を紹介するリポート",
    "一人の筆者が賛否両面を整理する評論",
    "明確な主張と提言で締めくくる寄稿文",
    _AB_GENRE,
]
_SEED_ADV_VIEW = [
    "時間の流れ（過去→現在→今後）に沿って書くこと",
    "具体的な事例や数字を中心に書くこと",
    "課題とその解決策という構図で書くこと",
    "一般的な通念に疑問を投げかける導入で始めること",
]
_SEED_AB_STANCE = [
    "Aは賛成、Bは反対の立場",
    "Aは積極的な推進、Bは慎重論の立場",
    "Aは個人の工夫を重視、Bは社会の仕組みづくりを重視する立場",
    "Aは効率や利便性を優先、Bは安全や安心を優先する立場",
]
# 경어 모드: 문서 유형 (사내/사외 구분 — 자사 상사·동료를 사외 인물과
# 동일하게 존경어로 다뤄버리는 오류를 막기 위해 목록을 분리한다)
_SEED_KEIGO_DOC_INTERNAL = [
    "上司への社内報告メール",
    "会議の議事録",
    "業務の引き継ぎ文書",
]
_SEED_KEIGO_DOC_EXTERNAL = [
    "取引先への依頼・案内文",
    "クレームへの対応・お詫び文",
    "社外向けプレゼンテーションの原稿",
]
# 학습 포커스 폴백 풀 (Gemini 능동 선정 실패 시) — JLPT N1/N0 전용
_SEED_N1_GRAMMAR = [
    "〜を余儀なくされる（やむを得ず〜する）",
    "〜に越したことはない（〜が一番良い）",
    "〜とあいまって（〜と相互に作用して）",
    "〜を皮切りに（〜を始まりとして）",
    "〜ないまでも（〜ほどではないが）",
    "〜きらいがある（〜という好ましくない傾向がある）",
    "〜にたえない（〜する価値がない・感情が抑えられない）",
    "〜んがために（〜する目的で）",
]
_SEED_IDIOM = [
    "拍車をかける（物事の進行を一段と速める）",
    "軌道に乗る（物事が順調に進み始める）",
    "一石を投じる（問題を提起して反響を呼ぶ）",
    "歯止めをかける（進行を食い止める）",
    "追い風となる（有利な状況になる）",
    "浮き彫りになる（はっきりと表れる）",
]
_SEED_BIZ_IDIOM = [
    "お力添えをいただく（協力してもらう）",
    "ご査収のほどお願いいたします（確認と受け取りの依頼）",
    "肝に銘じる（心に深く刻む）",
    "万全を期す（完全を目指して準備する）",
    "誠心誠意対応する（真心をもって対応する）",
    "ご高覧いただく（見ていただくの敬語表現）",
]

# 경어 모드: '오늘의 경어 포커스' (매일 2종 로테이션 — 所存です 등 상투구 편중 방지)
_SEED_KEIGO_FOCUS = [
    "尊敬語の特別動詞（おっしゃる・いらっしゃる・ご覧になる・お越しになる）",
    "謙譲語の特別動詞（伺う・拝見する・承る・申し伝える・存じます）",
    "お／ご＋授受表現（お目通しいただく・ご査収ください・お力添えいただく）",
    "クッション言葉（恐れ入りますが・差し支えなければ・お手数をおかけしますが）",
    "丁重語・改まり語（ございます・弊社・先般・後ほど・かねてより）",
]

# ── 조합식 주제 확장 부품 (내용 다양성: 풀 크기를 곱셈으로 확장) ──
# N4: 장소(12) × 사건(6) = 72개 조합
_N4_PLACES = [
    "スーパー", "図書館", "公園", "駅", "学校", "動物園",
    "郵便局", "病院", "レストラン", "デパート", "海", "山",
]
_N4_EVENTS = [
    "楽しかったこと", "困ったこと", "初めてしたこと",
    "友達と過ごした時間", "家族と過ごした時間", "びっくりしたこと",
]
# N3: 장면(10) × 각도(6) = 60개 조합
_N3_SCENES = [
    "アルバイト先", "旅行先", "料理教室", "スポーツジム", "商店街",
    "電車の中", "職場", "引っ越した町", "地域の行事", "オンライン授業",
]
_N3_ANGLES = [
    "経験した小さな失敗", "出会った人とのできごと", "気づいた変化",
    "学んだこと", "起きた思わぬ出来事", "続けている工夫",
]
# 비즈니스(N1/N0/JPT800/900): 부서(15) × 상황(8) = 120개 조합
_BIZ_DOMAINS = [
    "人事", "営業", "経理", "総務", "企画", "製造", "物流", "購買",
    "広報", "法務", "情報システム", "品質管理", "海外事業",
    "研究開発", "カスタマーサポート",
]
_BIZ_SITUATIONS = [
    "新制度の導入", "業務改善の提案", "トラブルへの対応と報告",
    "取引先との交渉", "社内研修の企画", "プロジェクトの進捗報告",
    "コスト削減の取り組み", "顧客満足度向上の施策",
]

LEVEL_DESC = {
    "JLPT N4": {
        "desc": "JLPT N4（基礎）",
        "vocab": "小学校3〜4年生レベルの語彙のみ。株・金利・政策・外交などの専門語は一切使わない。",
        "topic": "買い物・学校・天気・家族・食事・趣味・日常のできごと。",
        "grammar": "〜ます・〜です・〜てから・〜ので・〜たい・〜ている など基本文型のみ。",
        "example": (
            "今日は土曜日なので、お母さんと一緒にスーパーへ買い物に行きました。"
            "お店にはたくさんの野菜や果物が並んでいて、とてもにぎやかでした。"
            "私はいちごが好きなので、お母さんにお願いして買ってもらいました。"
            "レジで順番を待っている間、となりのお客さんがやさしく話しかけてくれました。"
            "家に帰ってから、買ってきた野菜でサラダを作るのを手伝いました。"
        ),
    },
    "JLPT N3": {
        "desc": "JLPT N3（初中級）",
        "vocab": "日常語彙。難しい専門語は使わず、身近な言葉で言い換える。",
        "topic": "日常生活・仕事・旅行・地域のニュース。",
        "grammar": "〜ながら・〜ために・〜によって・〜ようになる など初中級文型。",
        "example": (
            "近年、健康への関心が高まるにつれて、毎朝ジョギングをする人が増えている。"
            "早起きして体を動かすことで、一日の始まりを気持ちよく迎えられるからだ。"
            "特に都市部の公園では、朝の時間帯に多くの市民が運動する姿が見られるようになった。"
            "このような習慣は、生活習慣病の予防にも効果があると言われている。"
            "無理なく続けられる運動を日常に取り入れることが、健康維持の第一歩となる。"
        ),
    },
    "JLPT N2": {
        "desc": "JLPT N2（中級）",
        "vocab": "新聞・雑誌レベルの語彙。社会・経済の一般的な語彙は可。",
        "topic": "社会問題・環境・経済の一般的な話題。",
        "grammar": "〜に加えて・〜ざるを得ない・〜に伴い など中級文型。",
        "example": (
            "少子化が急速に進む中、政府はさまざまな支援策を講じているが、出生率の回復には至っていない。"
            "子育て費用の増大に加えて、働き方の柔軟性不足が若い世代の出産をためらわせる要因となっている。"
            "こうした背景から、企業における育児休業制度の充実が急務とされるようになった。"
            "一方で、地方自治体の中には独自の支援策を打ち出し、一定の成果を上げているところもある。"
            "少子化問題の解決には、社会全体で子育てを支える仕組みを整えていかざるを得ない。"
        ),
    },
    "JLPT N1": {
        "desc": "JLPT N1（上級）",
        # 1) 난해한 사자성어 제거, 종교 주제 제외
        "vocab": "評論・社説レベルの語彙。専門用語・抽象語は可。ただし難解な四字熟語・文語体・古典語は使わない。",
        "topic": "政治・経済・社会問題・文化・科学。宗教・信仰に関する話題は除く。",
        "grammar": "〜にほかならない・〜をもって・〜いかんによって など上級文型。",
        "example": (
            "経済格差の拡大は、単なる所得の問題にとどまらず、社会的分断を招きかねない構造的課題である。"
            "教育機会の不均等が固定化されるにつれ、階層の流動性は失われ、社会の活力が損なわれていく。"
            "こうした問題の根本には、成長の果実が一部に集中するという経済システムの歪みがあると言わざるを得ない。"
            "政策の有効性はその設計いかんによって大きく左右されるため、実証的な検証に基づく立案が求められる。"
            "格差是正に向けた取り組みは、社会の持続可能性を担保するためにも、早急に進めるべき課題にほかならない。"
        ),
    },
    "JLPT N0": {
        "desc": "JLPT N1超（専門・学術）",
        # 1) 난해한 사자성어 제거, 종교 주제 제외
        "vocab": "学術・専門語彙。高度な表現は可。ただし難解な四字熟語・文語体・古典語・日常では使わない専門語は使わない。",
        "topic": "学術・専門分野・政策・科学技術・ビジネス。哲学・宗教・信仰に関する話題は除く。",
        "grammar": "複雑な複文・論述体・接続表現など。倒置構文・文語体は使わない。",
        "example": (
            "再生可能エネルギーの導入拡大は、エネルギー安全保障の観点からも重要な政策課題となっている。"
            "太陽光や風力などの自然エネルギーを活用することで、化石燃料への依存度を下げることが期待されている。"
            "一方、電力の安定供給を確保するためには、蓄電技術の向上が不可欠である。"
            "各国政府は、カーボンニュートラルの実現に向けた具体的な目標を掲げ、取り組みを加速させている。"
            "企業においても、ESG経営の観点から環境負荷の低減が求められるようになっている。"
        ),
    },
}

LEVEL_DESC["JPT 300"] = {**LEVEL_DESC["JLPT N4"], "desc": "JPT 300点（JLPT N4相当・基礎）"}
LEVEL_DESC["JPT 400"] = {**LEVEL_DESC["JLPT N4"], "desc": "JPT 400点（JLPT N4上位相当）"}
LEVEL_DESC["JPT 500"] = {**LEVEL_DESC["JLPT N3"], "desc": "JPT 500点（JLPT N3相当）"}
LEVEL_DESC["JPT 600"] = {**LEVEL_DESC["JLPT N2"], "desc": "JPT 600点（JLPT N2相当）"}
LEVEL_DESC["JPT 700"] = {**LEVEL_DESC["JLPT N2"], "desc": "JPT 700点（JLPT N2上位相当）"}
LEVEL_DESC["JPT 800"] = {**LEVEL_DESC["JLPT N1"], "desc": "JPT 800点（JLPT N1相当）"}
LEVEL_DESC["JPT 900"] = {**LEVEL_DESC["JLPT N0"], "desc": "JPT 900点（JLPT N1超相当）"}
# 경어 카테고리: 기준 레벨의 어휘·문법을 상속하되 desc로 구분
LEVEL_DESC["JLPT N1(경어)"] = {**LEVEL_DESC["JLPT N1"], "desc": "JLPT N1（上級・ビジネス敬語）"}
LEVEL_DESC["JLPT N0(경어)"] = {**LEVEL_DESC["JLPT N0"], "desc": "JLPT N1超（専門・ビジネス敬語）"}

# ── N3/N4용 주제 풀 (RSS 대체) ────────────────────────
_TOPIC_POOL = {
    # N4 / JPT 300 / JPT 400
    "N4": [
        "スーパーでの買い物",
        "週末の家族の時間",
        "学校の給食",
        "雨の日の過ごし方",
        "好きな季節について",
        "ペットの世話",
        "誕生日のプレゼント",
        "近所の公園で遊ぶ",
        "朝ごはんを作る",
        "友達と映画を見に行く",
        "図書館で本を借りる",
        "バスや電車の乗り方",
        "学校のクラブ活動",
        "家の掃除を手伝う",
        "花屋さんで花を買う",
        "動物園に行く",
        "お正月の過ごし方",
        "夏祭りに行く",
        "近くのコンビニでの買い物",
        "家族で料理をする",
        "学校のテスト勉強",
        "友達と公園でサッカーをする",
        "お母さんへのプレゼントを探す",
        "駅で道を聞く",
        "病院で診察を受ける",
        "郵便局で荷物を送る",
        "新しい学校に転校する",
        "春の花見に行く",
        "冬の雪遊び",
        "夏休みの宿題をする",
    ],
    # N3 / JPT 500
    "N3": [
        "初めての一人旅",
        "地域のボランティア活動",
        "アルバイトの初日",
        "引っ越しの準備",
        "友人の結婚式に参加する",
        "健康のための運動習慣",
        "料理教室に通い始める",
        "職場の歓迎会",
        "スマートフォンを買い替える",
        "図書館でレポートを書く",
        "電車の遅延でのできごと",
        "近所の商店街の変化",
        "週末のサイクリング",
        "日本語学校での友人関係",
        "アパートを探す",
        "公共施設でのマナー",
        "地元の祭りを手伝う",
        "同僚との昼食時間",
        "自転車通勤を始める",
        "趣味のカメラ撮影",
        "旅行先での思わぬ出来事",
        "カフェでのリモートワーク",
        "近所の新しいレストラン",
        "友人との久しぶりの再会",
        "地域の防災訓練",
        "読書感想文を書く",
        "季節の変わり目と体調管理",
        "スポーツジムに入会する",
        "二日間の小旅行",
        "ふるさとへの帰省",
    ],
    # N1 / N0 / JPT 800 / JPT 900 — 비즈니스 주제 포함 (경어체 발동)
    "N1": [
        # 기존 비즈니스 전략·조직 주제
        "取引先へのメール対応",
        "会議の議事録作成",
        "プロジェクト進捗報告",
        "新入社員研修の企画",
        "クライアントへの提案書",
        "社内稟議書の作成",
        "業務改善の提言",
        "人事評価制度の見直し",
        "グローバル人材の育成",
        "デジタルトランスフォーメーション推進",
        "持続可能な経営戦略",
        "ダイバーシティと企業文化",
        "リモートワークの課題と対策",
        "M&Aによる事業拡大",
        "ESG投資と企業価値",
        # BJT 빈출 — 경어·대인 커뮤니케이션
        "クレーム対応と顧客への謝罪",
        "商談における価格交渉",
        "電話応対と取り次ぎの敬語表現",
        "上司への報告・連絡・相談",
        "社内会議の進行と発言",
        "採用面接の実施と評価",
        "顧客訪問とアポイントメントの調整",
        "見積書・請求書の確認と交渉",
        "契約書の読み合わせと締結",
        "社外向けプレゼンテーションの準備",
        "部下への業務指示と進捗確認",
        "社内コンプライアンス研修の実施",
        "危機管理とリスク対応の報告",
        "異文化ビジネスマナーと接待",
        "退職・異動の挨拶と引き継ぎ",
    ],
}

# ── 조합식 주제를 풀에 병합 (수제 30개 + 조합 = 90~150개) ──
_TOPIC_POOL["N4"] += [f"{p}で{e}" for p in _N4_PLACES for e in _N4_EVENTS]          # 30 + 72 = 102
_TOPIC_POOL["N3"] += [f"{s}で{a}" for s in _N3_SCENES for a in _N3_ANGLES]          # 30 + 60 = 90
_TOPIC_POOL["N1"] += [
    f"{d}部門における{s}" for d in _BIZ_DOMAINS for s in _BIZ_SITUATIONS
]                                                                                    # 30 + 120 = 150

def _get_topic_pool(label: str) -> list:
    """레벨에 맞는 주제 풀 반환."""
    if label in {"JLPT N4", "JPT 300", "JPT 400"}:
        return _TOPIC_POOL["N4"]
    if label in {"JLPT N1", "JLPT N0", "JPT 800", "JPT 900"}:
        return _TOPIC_POOL["N1"]
    return _TOPIC_POOL["N3"]  # JLPT N3, JPT 500, N2

# ── Gemini API 공통 호출 ──────────────────────────────
# gemini-2.0-flash / gemini-2.0-flash-lite는 2026-06-01부로 Google이 서비스 종료함.
# gemini-3-flash-preview도 404(2026-12-16 확인)로 더는 쓸 수 없어 제외함.
# 2.5세대를 우선 유지하고, 마지막 폴백은 3.5 → 3.6 순으로 유지.
# gemini-3.6-flash는 3.5가 서비스 종료되는 경우를 대비한 예비 폴백 —
# 아직 사용 이력이 없다면 무료 등급에서 실제로 제공되는지 미검증 상태이니
# 이 모델까지 폴백이 내려가는 로그가 보이면 결과를 확인할 것.
_GEMINI_MODELS = ["gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-3.5-flash", "gemini-3.6-flash"]

class GeminiClient:
    """Gemini 호출 의존성. 모델 목록·재시도 정책을 바꿀 때는 호출부 함수 본문을
    고치는 대신 이 클래스를 교체(또는 다른 구현을 주입)한다."""

    def __init__(self, api_key: str = None, models: list = None):
        self.api_key = GEMINI_API_KEY if api_key is None else api_key
        self.models = list(models) if models else list(_GEMINI_MODELS)

    @property
    def available(self) -> bool:
        """SDK 미설치·키 미설정 시 False — 호출부의 조기 반환 판단에 사용."""
        return bool(GEMINI_AVAILABLE and self.api_key)

    def generate(self, prompt: str, temperature: float = 0.1, max_tokens: int = 1024,
                 json_output: bool = False, thinking_budget: int = 0) -> str:
        """quota/503 오류 시 대기 후 재시도, 모델 폴백 포함.
        thinking_budget은 2.5 계열에만 적용된다(max_tokens를 함께 소모하므로 여유를 둘 것)."""
        if not self.available:
            return ""
        client = google_genai.Client(api_key=self.api_key)
        saw_quota_error = False
        for model_id in self.models:
            print(f"[Gemini] 모델 시도: {model_id}")
            for attempt in range(2):
                try:
                    config_kwargs = {
                        "temperature": temperature,
                        "max_output_tokens": max_tokens,
                    }
                    # gemini-2.5 계열은 thinking 토큰이 max_output_tokens를 소모해
                    # 응답이 절단(5~7줄)되므로 thinking을 비활성화
                    if "2.5" in model_id:
                        config_kwargs["thinking_config"] = genai_types.ThinkingConfig(
                            thinking_budget=thinking_budget
                        )
                    if json_output:
                        config_kwargs["response_mime_type"] = "application/json"
                    response = client.models.generate_content(
                        model=model_id,
                        contents=prompt,
                        config=genai_types.GenerateContentConfig(**config_kwargs),
                    )
                    return response.text or ""
                except Exception as e:
                    err = str(e)
                    is_quota = "429" in err or "quota" in err.lower()
                    if is_quota:
                        saw_quota_error = True
                    if is_quota and attempt == 0:
                        m = re.search(r"retry in (\d+(?:\.\d+)?)", err)
                        wait = int(float(m.group(1))) + 5 if m else 60
                        print(f"[Gemini] {model_id} 한도 초과. {wait}초 대기 후 재시도...")
                        time.sleep(wait)
                        continue
                    if is_quota:
                        print(f"[Gemini] {model_id} 재시도 실패 → 10초 후 다음 모델로 전환")
                        time.sleep(10)
                        break
                    is_unavailable = "503" in err or "UNAVAILABLE" in err
                    if is_unavailable and attempt == 0:
                        print(f"[Gemini] {model_id} 서버 과부하(503). 30초 대기 후 재시도...")
                        time.sleep(30)
                        continue
                    if is_unavailable:
                        print(f"[Gemini] {model_id} 503 재시도 실패 → 다음 모델로 전환")
                        time.sleep(10)
                        break
                    # 429/503이 아닌 오류(예: 404 — 모델 폐기/미지원)는 이 모델만 포기하고
                    # 즉시 끝내지 말고 폴백 리스트의 다음 모델로 넘어간다.
                    print(f"[Gemini] {model_id} API 오류(폴백 전환): {e}")
                    break
        if saw_quota_error:
            # quota(429)로 인한 전멸은 run_log.txt를 통해 결과 알림 메일
            # 본문에도 노출시켜, 콘솔 로그를 직접 열어보지 않아도 결제
            # 설정 필요 여부를 바로 알 수 있게 한다.
            _rlog("[Gemini] 모든 모델이 요청 한도(quota) 초과로 실패 — 무료 등급 한도를"
                  " 초과했을 가능성이 높습니다. Google AI Studio에서 결제 설정(유료 등급"
                  " 전환)을 검토하세요: https://aistudio.google.com/usage")
        else:
            print("[Gemini] 모든 모델 실패")
        return ""

# ── 폰트 탐색 ─────────────────────────────────────────
def find_font() -> str:
    env_font = os.environ.get("JAPANESE_FONT_PATH")
    if env_font and os.path.exists(env_font):
        return env_font
    system = platform.system()
    if system == "Darwin":
        for f in [
            "/System/Library/Fonts/ヒラギノ角ゴシック W3.ttc",
            "/Library/Fonts/Osaka.ttf",
        ]:
            if os.path.exists(f):
                if f.endswith(".ttf"):
                    return f
                print(f"[경고] macOS TTC 폰트: {f} — JAPANESE_FONT_PATH에 .ttf 지정 필요")
    if system == "Windows":
        for f in [
            r"C:\Windows\Fonts\msgothic.ttc",
            r"C:\Windows\Fonts\meiryo.ttc",
            r"C:\Windows\Fonts\YuGothR.ttc",
        ]:
            if os.path.exists(f):
                print(f"[경고] TTC 폰트 사용 중: {f}")
                return f
    for pattern in [
        "/usr/share/fonts/opentype/ipafont-gothic/ipag.ttf",
        "/usr/share/fonts/truetype/ipafont-gothic/ipag.ttf",
        "/usr/share/fonts/**/*ipag*.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/**/*CJK*Regular*.ttc",
    ]:
        hits = glob.glob(pattern, recursive=True)
        if hits:
            return sorted(hits)[0]
    raise FileNotFoundError(
        "Japanese font not found. Set JAPANESE_FONT_PATH env var to a .ttf file path."
    )

# ── 유틸 ──────────────────────────────────────────────
def is_japanese(text: str) -> bool:
    return bool(re.search(r"[ぁ-んァ-ン一-鿿]", text))

def sanitize_text(text: str) -> str:
    text = "".join(c for c in text if ord(c) <= 0xFFFF)
    return text.replace("\r\n", "\n").replace("\r", "\n")

def get_week_of_month(dt: datetime.date) -> int:
    return (dt.day + dt.replace(day=1).weekday() - 1) // 7 + 1

def has_block_keyword(text: str) -> bool:
    """Gemini 안전필터 차단 가능성 높은 키워드 포함 여부."""
    return any(kw in text for kw in _BLOCK_KEYWORDS)

# ── 문장 완성도 검증 ──────────────────────────────────
_SENTENCE_END = set("。！？")
_CLOSING_QUOTES = set("」』）")
_SECTION_HEADERS = ("【Aの意見】", "【Bの意見】")

def _sentence_ends_properly(s: str) -> bool:
    if not s:
        return False
    last = s[-1]
    if last in _SENTENCE_END:
        return True
    if last in _CLOSING_QUOTES and len(s) >= 2 and s[-2] in _SENTENCE_END:
        return True
    return False

def _merge_split_lines(lines: list) -> list:
    merged = []
    i = 0
    while i < len(lines):
        current = lines[i]
        if current in _SECTION_HEADERS:
            merged.append(current)
            i += 1
            continue
        if not _sentence_ends_properly(current) and i + 1 < len(lines):
            next_line = lines[i + 1]
            combined = current + next_line
            if _sentence_ends_properly(combined) or _continuation_needed(current, next_line):
                print(f"[병합 복구] '{current[:30]}...' + '{next_line[:30]}...'")
                merged.append(combined)
                i += 2
                continue
        merged.append(current)
        i += 1
    return merged

_CONTINUATION_START = re.compile(
    r"^(と|が|を|に|で|は|も|か|な|の|より|から|まで|として|について|によって|において)"
)

def _continuation_needed(current: str, next_line: str) -> bool:
    if current and current[-1] == "、":
        return True
    if _CONTINUATION_START.match(next_line):
        return True
    if current and current[-1] in _CLOSING_QUOTES:
        return True
    return False

# 경어 상투구 게이트: 프롬프트 지시(2회まで)에 여유를 둔 상한 — 초과 시 재시도
_KEIGO_STOCK_LIMIT = 3
_KEIGO_STOCK_PHRASES = ["所存で", "申し上げます", "させていただき", "いたします", "てまいり"]

def _keigo_stock_overused(sentences: list) -> list:
    """상한 초과 상투구를 [(표현, 횟수)]로 반환. 비어 있으면 통과."""
    text = "".join(sentences)
    return [
        (kw, text.count(kw))
        for kw in _KEIGO_STOCK_PHRASES
        if text.count(kw) > _KEIGO_STOCK_LIMIT
    ]

def validate_sentences(sentences: list, label: str, keigo_doc: bool = False) -> list:
    cleaned = []
    for line in sentences:
        line = sanitize_text(line.strip())
        # Gemini가 붙이는 목록 번호("1. ", "2) ", "・", "①" 등)만 제거한다.
        # 숫자만으로 무조건 잘라내면 "2024年1月"처럼 문장 내용에 포함된
        # 연도·수치까지 번호로 오인해 삭제해버리므로, 번호 뒤에 구분자
        # (마침표・닫는괄호・쉼표)가 붙어 있을 때만 목록 번호로 간주한다.
        line = re.sub(r"^(?:\d{1,2}[\.\)、]|[①-⑩]|[・\-\*])\s*", "", line).strip()
        if not line or not is_japanese(line):
            continue
        cleaned.append(line)

    cleaned = _merge_split_lines(cleaned)

    incomplete = [s for s in cleaned if s and not _sentence_ends_properly(s) and s not in _SECTION_HEADERS]
    if incomplete:
        print("\n" + "=" * 60)
        print(f"[경고] 불완전 문장 {len(incomplete)}개 발견 — 유효 문장만 유지")
        print(f"레벨: {label}")
        print("=" * 60)
        for i, s in enumerate(cleaned, 1):
            mark = " ← 불완전" if not _sentence_ends_properly(s) else ""
            print(f"{i:2}. {s}{mark}")
        print("=" * 60)
        cleaned = [s for s in cleaned if _sentence_ends_properly(s) or s in _SECTION_HEADERS]
        if not cleaned:
            return []

    valid = [s for s in cleaned if len(s) >= 10 or s in _SECTION_HEADERS]

    if len([s for s in valid if s not in _SECTION_HEADERS]) < 10:
        print(f"[경고] 문장 수 부족: {len(valid)}개 (10개 필요 — 재시도)")
        return []

    if "【Aの意見】" in valid or "【Bの意見】" in valid:
        if not ("【Aの意見】" in valid and "【Bの意見】" in valid):
            print("[경고] A/B 형식 불완전 — 재시도")
            return []
        _bi = valid.index("【Bの意見】")
        _ac = len([s for s in valid[:_bi] if s not in _SECTION_HEADERS])
        _bc = len([s for s in valid[_bi + 1:] if s not in _SECTION_HEADERS])
        if _ac < 8 or _bc < 8:
            print(f"[경고] A/B 분량 부족 (A:{_ac}문, B:{_bc}문) — 재시도")
            return []

    if keigo_doc:
        overused = _keigo_stock_overused(valid)
        if overused:
            detail = ", ".join(f"「{k}」×{n}" for k, n in overused)
            _rlog(f"[경고] 경어 상투구 과다: {detail} (상한 {_KEIGO_STOCK_LIMIT}회) — 재시도")
            return []

    return valid

# ── N3/N4: 주제 풀에서 랜덤 선택 ─────────────────────
def pick_topic(label: str) -> tuple:
    """N3/N4용 — 주제 풀에서 랜덤으로 주제 선택. (title, url) 형식 반환."""
    pool = _get_topic_pool(label)
    topic = random.choice(pool)
    _rlog(f"[주제 풀] 선택된 주제: {topic} (풀 크기: {len(pool)})")
    return topic, ""

# ── N2 이상: NHK RSS 크롤링 ──────────────────────────
def _is_stale(pub_date: str) -> bool:
    """기사 발행일이 ARTICLE_MAX_AGE_DAYS보다 오래됐는지. 날짜를 읽을 수 없으면 통과시킨다."""
    try:
        published = parsedate_to_datetime(pub_date)
    except (TypeError, ValueError):
        return False
    if published.tzinfo is None:
        published = published.replace(tzinfo=datetime.timezone.utc)
    age = datetime.datetime.now(datetime.timezone.utc) - published
    return age > datetime.timedelta(days=ARTICLE_MAX_AGE_DAYS)

class NewsSource:
    """뉴스 제목 수집 의존성. 피드 목록·필터·수집 방식을 바꿀 때는 호출부를
    고치는 대신 이 클래스를 교체(또는 다른 구현을 주입)한다."""

    def __init__(self, feeds: list = None, headers: dict = None, timeout: int = 15):
        self.feeds = list(feeds) if feeds else list(NHK_RSS_LIST)
        self.headers = dict(headers) if headers else dict(HEADERS)
        self.timeout = timeout

    def fetch_titles(self, count: int = 10, used_articles: list = None) -> list:
        """RSS에서 뉴스 제목 수집. 차단 키워드 포함 제목, 이미 사용한 기사
        (제목 또는 URL 일치), 오래된 기사는 미리 제거."""
        collected = []
        # 같은 기사가 여러 피드에 실리므로 이번에 수집한 것도 seen에 더해 중복을 막는다
        seen = {v for a in (used_articles or []) for v in (a["title"], a["url"]) if v}
        skipped_used = skipped_stale = 0
        rss_urls = self.feeds[:]
        random.shuffle(rss_urls)
        for rss_url in rss_urls:
            if len(collected) >= count:
                break
            try:
                r = requests.get(rss_url, headers=self.headers, timeout=self.timeout)
                r.raise_for_status()
                soup = BeautifulSoup(r.content, "xml")
                items = soup.find_all("item")
                random.shuffle(items)
                for item in items:
                    t = item.find("title")
                    l = item.find("link")
                    if not t or not l:
                        continue
                    title = t.text.strip()
                    url = l.text.strip()
                    if not is_japanese(title):
                        continue
                    if title in seen or url in seen:
                        skipped_used += 1
                        continue
                    d = item.find("pubDate")
                    if d and _is_stale(d.text.strip()):
                        skipped_stale += 1
                        continue
                    if has_block_keyword(title):
                        print(f"[RSS 필터] 차단 키워드 포함 제목 제외: {title}")
                        continue
                    collected.append((title, url))
                    seen.update((title, url))
                    if len(collected) >= count:
                        break
            except Exception as e:
                print(f"RSS crawl failed ({rss_url}): {e}")
        _rlog(f"RSS 수집 완료: {len(collected)}개"
              f" (중복 제외 {skipped_used}개, {ARTICLE_MAX_AGE_DAYS}일 경과 제외 {skipped_stale}개)")
        if not collected and skipped_stale:
            _rlog("[경고] RSS에 최근 기사가 없음 — 피드 갱신 중단 의심, NHK RSS 주소 변경 여부 확인 필요")
        return collected

def select_title_with_gemini(title_pairs: list, label: str, gemini: GeminiClient) -> tuple:
    """수집된 제목 중 레벨에 맞는 제목 1개를 Gemini가 선택."""
    if len(title_pairs) == 1:
        return title_pairs[0]
    if not gemini.available:
        return random.choice(title_pairs) if title_pairs else ("今日のニュース", "")

    lv = LEVEL_DESC.get(label, LEVEL_DESC["JLPT N2"])
    title_list = "\n".join(f"{i+1}. {t}" for i, (t, _) in enumerate(title_pairs))
    prompt = f"""あなたはJLPT・JPT専門の日本語教師です。

【今日のレベル】{lv['desc']}
【レベルの語彙基準】{lv['vocab']}
【レベルの話題基準】{lv['topic']}

【ニュースタイトル一覧】
{title_list}

上記のタイトルの中から、{lv['desc']}レベルの学習者に最も適したテーマのタイトルを1つ選んでください。
・暴力・犯罪・死亡・事故に関するタイトルは選ばないこと
・宗教・信仰・スピリチュアルに関するタイトルは選ばないこと
・{lv['desc']}レベルに合わない難解な専門語を含むタイトルは選ばないこと
・選んだタイトルの番号だけを答えてください（例：3）"""

    answer = gemini.generate(prompt, temperature=0.0, max_tokens=10)
    match = re.search(r"\d+", answer)
    if match:
        idx = int(match.group()) - 1
        if 0 <= idx < len(title_pairs):
            selected = title_pairs[idx]
            print(f"Gemini selected title #{idx+1}: {selected[0]}")
            return selected
    return title_pairs[0] if title_pairs else ("今日のニュース", "")

# ── 문장 생성 ─────────────────────────────────────────
# 온도 사다리: 첫 시도는 다양성 우선(0.8), 검증 실패로 재시도할수록
# 보수적인 온도로 내려가 최종 전송 성공률을 보전한다.
_TEMP_LADDER = [0.8, 0.6, 0.3, 0.1]

# 논술체(だ・である) 공통 규칙 — 경어 레벨의 논술 모드와 N2/N3급이 공유 (중복 제거)
_STYLE_RONJUTSU_RULES = """・常体（だ・である体）を基本としつつ、文末は「〜である」ばかりに偏らせず、「〜だ」「〜という」「〜とされる」「〜と言える」「〜ている」「〜のだ」なども自然に織り交ぜる（「〜である」を3文以上連続させない）
・客観的な視点で事実・現状・背景を説明する論述文にすること
・感情描写や登場人物の心理描写は禁止"""

# ことわざ・격언(교훈적 상투구) 금지 — 관용구(拍車をかける 등 비유적 표현)는 별개이며 금지 대상이 아니다.
# 이전에는 비즈니스 경어 문서(_NO_FILLER_RULE)에만 적용됐으나, 무표기 N0/N1 논술문·N2/N3
# 해설기사도 20문장 채우기용 속담·격언 사설이 섞일 수 있어 논술체 공통 규칙으로 승격했다.
_NO_PROVERB_RULE = (
    "・テーマと直接関係のないことわざ・格言・一般論・精神論（「〜は企業の顔」"
    "「一事が万事」「情けは人のためならず」等、教訓を述べるだけの決まり文句）は一切書かない。"
    "ただし、テーマの説明に自然に使う比喩的な慣用句（「拍車をかける」「軌道に乗る」等）は禁止ではない"
)

def _pick_adv_seed() -> tuple:
    """상급(논술) 시드 선택. (ab_mode, ab_stance, seed_lines) 반환.
    경어 레벨의 논술 모드와 N2급이 동일 로직을 공유한다 (중복 제거)."""
    _sg = random.choice(_SEED_ADV_GENRE)
    if _sg == _AB_GENRE:
        ab_stance = random.choice(_SEED_AB_STANCE)
        _rlog(f"[시드] A/B 대립 의견문 모드: {ab_stance}")
        return True, ab_stance, ""
    _sv = random.choice(_SEED_ADV_VIEW)
    _rlog(f"[시드] 장르: {_sg} / 관점: {_sv}")
    return False, "", f"・記事の種類：{_sg}\n・{_sv}"

def _gemini_keigo_focus(gemini: GeminiClient) -> list:
    """수동 실행 전용: 고정 풀(_SEED_KEIGO_FOCUS) 대신 Gemini가
    오늘의 경어 포커스 2종을 능동적으로 선정한다. 실패 시 빈 리스트(→고정 풀 폴백)."""
    prompt = """あなたは日本語のビジネス敬語の専門家です。
ビジネス文書・ビジネス会話で使われる敬語表現の中から、今日学習者が練習すべき敬語のカテゴリを2つ、あなた自身が自由に選んでください。

・定番の表現（「申し上げます」「所存です」「いたします」等）以外の、幅広いレパートリーから選ぶこと
・2つは互いに異なる種類にすること（尊敬語・謙譲語・丁重語・美化語・クッション言葉・ビジネス慣用句・改まり語 など）
・出力は2行のみ。1行に1つ、「カテゴリ名（具体例1・具体例2・具体例3）」の形式で書くこと
・説明・番号・記号・前置きは一切書かない"""
    raw = gemini.generate(prompt, temperature=1.0, max_tokens=300)
    lines = [l.strip("・-* 　") for l in raw.split("\n") if l.strip()]
    lines = [l for l in lines if is_japanese(l)]
    return lines[:2] if len(lines) >= 2 else []

# ── 학습 포커스: N1급(JLPT N1/N0 전용) 문법·관용표현 능동 선정 ──
def _focus_key(display: str) -> str:
    """표시문에서 본문 검증용 핵심 문자열 추출.
    '〜を余儀なくされる（意味）' → 'を余儀なくされる'"""
    core = display.split("（")[0]
    core = core.replace("〜", " ").replace("～", " ")
    parts = [p for p in re.split(r"[ ・/／、]", core) if p]
    return max(parts, key=len) if parts else ""

class StudyHistoryStore:
    """반복 회피용 학습 이력 저장소 의존성. 저장 위치·윈도우 크기·문말 감지 방식을
    바꿀 때는 호출부를 고치는 대신 이 클래스를 교체(또는 다른 구현을 주입)한다."""

    def __init__(self, path: str = None, window: int = STUDY_HISTORY_WINDOW,
                 ending_len: int = ENDING_PHRASE_LEN,
                 ending_window: int = ENDING_PHRASE_WINDOW,
                 ending_min_runs: int = ENDING_PHRASE_MIN_RUNS):
        self.path = STUDY_HISTORY_FILE if path is None else path
        self.window = window
        self.ending_len = ending_len
        self.ending_window = ending_window
        self.ending_min_runs = ending_min_runs

    def load(self) -> dict:
        """최근 선정된 문법·관용표현 키, 최근 실행별 문장 끝맺음 구절을 리포에
        커밋된 JSON에서 읽는다. 파일이 없거나 손상됐으면 빈 이력으로 시작
        (첫 실행/이력 유실에 안전)."""
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            return {
                "grammar": [str(x) for x in data.get("grammar", [])],
                "idiom": [str(x) for x in data.get("idiom", [])],
                "ending_phrases": [[str(p) for p in run] for run in data.get("ending_phrases", [])],
                "articles": [{"title": str(a.get("title", "")), "url": str(a.get("url", ""))}
                             for a in data.get("articles", [])],
            }
        except (OSError, ValueError):
            return {"grammar": [], "idiom": [], "ending_phrases": [], "articles": []}

    def extract_ending_phrases(self, sentences: list) -> list:
        """문장별 끝맺음 마지막 ending_len자(종결부호 제외)를 추출.
        형태소 분석 없이 상투적 문말 표현(예: '喫緊の課題である') 반복을 감지하기 위한
        문자 단위 근사치 — 짧은 문장은 제외, 실행 내 중복은 제거."""
        phrases = []
        for s in sentences:
            if s in _SECTION_HEADERS:
                continue
            core = s.rstrip("。！？」』）")
            if len(core) >= self.ending_len:
                phrases.append(core[-self.ending_len:])
        return list(dict.fromkeys(phrases))

    def overused_endings(self, hist: dict = None) -> list:
        """최근 ending_window회 실행 중 ending_min_runs회 이상 등장한 문말 표현 목록.
        실행 1회당 1표만 센다(실행 내 중복 제거는 추출 단계에서 이미 처리)."""
        hist = self.load() if hist is None else hist
        counts = {}
        for run_phrases in hist.get("ending_phrases", []):
            for p in set(run_phrases):
                counts[p] = counts.get(p, 0) + 1
        return [p for p, c in counts.items() if c >= self.ending_min_runs]

    def record(self, study_focus: list, sentences: list, title: str = "", url: str = ""):
        """오늘 실제로 채택된 학습 항목, 문장 끝맺음 구절, 뉴스 기사(url이 있을 때만)를 이력에 반영하고
        각각 최근 윈도우만 남겨 저장. 실패해도 본 실행(PDF/메일 발송)에 영향
        주지 않도록 예외를 삼킨다."""
        hist = self.load()
        for kind, _, key in (study_focus or []):
            if not key:
                continue
            bucket = "grammar" if kind == "문법" else "idiom"
            hist[bucket] = [k for k in hist[bucket] if k != key] + [key]
            hist[bucket] = hist[bucket][-self.window:]
        ending_phrases = self.extract_ending_phrases(sentences)
        if ending_phrases:
            hist["ending_phrases"] = (hist["ending_phrases"] + [ending_phrases])[-self.ending_window:]
        if url:
            hist["articles"] = (hist["articles"] + [{"title": title, "url": url}])[-ARTICLE_HISTORY_WINDOW:]
        try:
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(hist, f, ensure_ascii=False, indent=2)
                f.write("\n")
        except OSError as e:
            print(f"[경고] 학습 이력 저장 실패: {e}")

    def sample_avoiding(self, pool: list, n: int, recent_keys: list) -> list:
        """이력에 없는 항목 우선 샘플링. 회피 가능한 후보가 부족하면(작은 폴백 풀이
        최근 윈도우에 다 뒤덮인 경우) 회피를 포기하고 전체 풀에서 뽑는다."""
        candidates = [x for x in pool if _focus_key(x) not in recent_keys]
        if len(candidates) < n:
            candidates = pool
        return random.sample(candidates, min(n, len(candidates)))

def _gemini_study_focus(theme: str, business: bool, gemini: GeminiClient,
                        history: StudyHistoryStore, include_idiom: bool = True) -> list:
    """주제(theme)에 자연스럽게 어울리는 학습 항목을 Gemini가 능동 선정. (종류, 표시문, 검증키) 리스트 반환.
    JLPT N1/N0: N1 문법 3 + 관용표현 2 / JPT 800·900: N1 문법 3만 (관용 제외 —
    JPT는 관용표현을 배우는 용도가 아님). 실패 시 고정 풀 폴백.
    직전까지 다룬 항목(최근 window회)은 프롬프트에서 회피 지시하고,
    폴백 샘플링에서도 우선 제외한다 — 특정 단어가 반복돼 새 어휘를 못 배우는 것을 막기 위함."""
    hist = history.load()
    idiom_kind = ("ビジネス文書・ビジネス会話でよく使われる慣用表現・決まり文句"
                  if business else "新聞・評論で使われる慣用句・比喩表現")
    avoid_grammar = "、".join(hist["grammar"])
    avoid_idiom = "、".join(hist["idiom"]) if include_idiom else ""
    if include_idiom:
        items_part = f"""1. JLPT N1レベルの文法パターンを3つ（定番に偏らず、毎回異なる組み合わせになるよう幅広いレパートリーから選ぶ）
2. {idiom_kind}を2つ
　　（教訓・処世訓を述べることわざ・格言「情けは人のためならず」等は選ばないこと。
　　比喩的な言い回しである慣用句・慣用表現に限る）

【出力形式 — 厳守】
・合計5行のみ。1行に1項目
・文法は「文法：パターン（短い意味）」、慣用表現は「慣用：表現（短い意味）」の形式"""
    else:
        items_part = """JLPT N1レベルの文法パターンを3つ（定番に偏らず、毎回異なる組み合わせになるよう幅広いレパートリーから選ぶ）

【出力形式 — 厳守】
・合計3行のみ。1行に1項目
・「文法：パターン（短い意味）」の形式"""
    avoid_part = ""
    if avoid_grammar:
        avoid_part += f"・文法は直近で既に扱った次の項目と同じものを選ばないこと：{avoid_grammar}\n"
    if avoid_idiom:
        avoid_part += f"・慣用表現は直近で既に扱った次の項目と同じものを選ばないこと：{avoid_idiom}\n"
    prompt = f"""あなたは日本語教育の専門家です。次のテーマの読み物に添える学習項目を選んでください。

【テーマ】「{theme}」（{'ビジネス文書' if business else 'だ・である調の解説記事'}）

このテーマの文章の中で、無理なく自然に使える項目だけを選ぶこと。テーマや文体に合わない項目は選ばないこと。
学習者が毎回新しい語彙・表現に触れられるよう、同じ項目の繰り返しを避けることが重要です。

{items_part}
{avoid_part}・説明・番号・前置きは一切書かない"""
    raw = gemini.generate(prompt, temperature=1.0, max_tokens=400)
    grammar, idiom = [], []
    for l in (x.strip("・-* 　") for x in raw.split("\n") if x.strip()):
        if l.startswith("文法：") and len(grammar) < 3:
            grammar.append(l[len("文法："):].strip())
        elif include_idiom and l.startswith("慣用：") and len(idiom) < 2:
            idiom.append(l[len("慣用："):].strip())
    if len(grammar) < 3 or (include_idiom and len(idiom) < 2):
        grammar = history.sample_avoiding(_SEED_N1_GRAMMAR, 3, hist["grammar"])
        idiom = (history.sample_avoiding(_SEED_BIZ_IDIOM if business else _SEED_IDIOM, 2, hist["idiom"])
                 if include_idiom else [])
        _rlog("[학습 포커스] Gemini 선정 실패 → 고정 풀 폴백(이력 회피 적용)")
    focus = ([("문법", g, _focus_key(g)) for g in grammar]
             + [("관용", i, _focus_key(i)) for i in idiom])
    _rlog("[학습 포커스] " + " / ".join(f"{k}:{d.split('（')[0]}" for k, d, _ in focus))
    return focus

def _focus_usage(sentences: list, study_focus: list) -> tuple:
    """본문에서 학습 항목 사용 여부 검사 → (사용 수, 누락 표시문 리스트)."""
    text = "".join(sentences)
    used = sum(1 for _, _, key in study_focus if key and key in text)
    missing = [d.split("（")[0] for _, d, key in study_focus if not key or key not in text]
    return used, missing

def write_story_with_gemini(theme: str, label: str, gemini: GeminiClient,
                            history: StudyHistoryStore, attempt: int = 0,
                            business_doc: bool = False,
                            study_focus: list = None) -> list:
    """주제로 Gemini가 지정 레벨 읽기 자료(20문장) 창작."""
    if not gemini.available:
        print("Gemini API not available.")
        return []

    lv = LEVEL_DESC.get(label, LEVEL_DESC["JLPT N3"])
    is_beginner = label in {"JLPT N4", "JPT 300", "JPT 400"}
    is_keigo    = label in KEIGO_LEVELS  # N1 / JPT800 / N0 / JPT900

    # ── 오늘의 시드 선택 (프롬프트 고정화 방지) ──
    ab_mode = False
    ab_stance = ""
    seed_lines = ""
    doc_kind = None  # 경어 비즈니스 문서 전용: "internal"(사내향) / "external"(사외향)
    if is_beginner:
        _sp = random.choice(_SEED_N4_PURPOSE)
        _se = random.choice(_SEED_N4_ENDING)
        seed_lines = f"・今日書く日記の種類：{_sp}\n・{_se}"
        _rlog(f"[시드] 서술: {_sp} / 마무리: {_se}")
    elif is_keigo:
        if business_doc:
            # 사내향/사외향을 먼저 정해야 문체 지시(존경어 vs 겸양어 대상)를 올바르게 분기할 수 있다.
            doc_kind = random.choice(["internal", "external"])
            _sd = random.choice(
                _SEED_KEIGO_DOC_INTERNAL if doc_kind == "internal" else _SEED_KEIGO_DOC_EXTERNAL
            )
            _sf = _gemini_keigo_focus(gemini)  # 수동/스케줄 공통: Gemini 능동 선정, 실패 시 고정 풀
            if _sf:
                _rlog(f"[경어 포커스] Gemini 능동 선정: {_sf[0]} / {_sf[1]}")
            else:
                _sf = random.sample(_SEED_KEIGO_FOCUS, 2)
            seed_lines = (
                f"・「{_sd}」の本文として書くこと"
                f"（件名・宛名・挨拶・署名は書かない）\n"
                f"・今日の敬語フォーカス：次の2種類の敬語表現のうち、場面に自然に合うものを正確に使うこと（無理に使わない）\n"
                f"　　1. {_sf[0]}\n"
                f"　　2. {_sf[1]}"
            )
            _rlog(f"[시드] 경어 문서: {_sd} ({doc_kind}) / 포커스: {_sf[0][:20]}... + {_sf[1][:20]}...")
        else:
            ab_mode, ab_stance, seed_lines = _pick_adv_seed()
    elif label in {"JLPT N3", "JPT 500"}:
        _sg = random.choice(_SEED_N3_GENRE)
        _sv = random.choice(_SEED_MID_VIEW)
        seed_lines = f"・記事の種類：{_sg}（だ・である調を維持すること）\n・{_sv}"
        _rlog(f"[시드] 장르: {_sg} / 관점: {_sv}")
    else:
        ab_mode, ab_stance, seed_lines = _pick_adv_seed()

    if is_beginner:
        style_instruction = """【文体】
・一人称（私）で書く短い日記・エッセイ形式
・会話文（「〜」と言った）は使わない
・ですます調（〜ます・〜です）で統一する
・一続きの体験談として自然に流れる文章にすること"""
        scene_instruction = "に関する短いエッセイ（日記風）"

    elif is_keigo and business_doc:
        # 비즈니스 문서 확정 → 경어 지시만 전송 (である 지시 혼재 제거)
        # 목적과 무관한 격언・일반론・인물 평가는 사내/사외 공통으로 금지 (20문장 채우기용 사설 방지)
        _NO_FILLER_RULE = (
            f"{_NO_PROVERB_RULE}\n"
            "・登場人物（自社・他社を問わない）の体調・勤務態度・人柄への評価的な感想は書かない"
        )
        if doc_kind == "internal":
            # 사내향 문서: 읽는 사람이 사내 인물(상사 포함)이거나, 사내 인물의 행동을
            # 다른 사내 인물에게 전달하는 문서 → 자사 인물에게는 존경어를 쓰지 않는다 (우치소토 원칙)
            style_instruction = f"""【文体・敬語ルール（社内向け文書）】
・謙譲語（「〜いたします」「拝見する」「お伺いする」等）・丁重語・丁寧語（「〜でございます」「〜ております」等）を中心に使うこと
・自社の人物（上司・部長・同僚など）の行為を第三者（読み手を含む社内の人）に説明するときは、
  尊敬語ではなく謙譲語・丁重語・普通の表現を使うこと
  （例：「ご対応なさる」ではなく「対応する／対応いただく」、「いらっしゃいます」ではなく「います／おります」、
  「ご帰社次第」ではなく「帰社次第／戻り次第」）
・尊敬語は、社内の目上の人物に直接語りかけ、その人物自身に依頼する場面（「〜いただけますでしょうか」等の依頼表現）に限って最小限使ってよい。
  上司の行動を単に説明・報告する文では尊敬語を使わない
・ビジネスメール・報告書・議事録・引き継ぎ文書など実際の実務場面で使われる表現を中心にすること
・文末表現の偏り禁止：「〜いたします」「〜ております」「〜させていただきます」など、同じ文末表現は文書全体で2回まで。同じ文末を2文連続で使わない
{_NO_FILLER_RULE}
・感情描写や登場人物の心理描写は禁止"""
        else:
            style_instruction = f"""【文体・敬語ルール（社外向け文書）】
・尊敬語（「〜していただく」「〜なさる」「ご〜ください」等）・
  謙譲語（「〜いたします」「拝見する」「お伺いする」等）・
  丁寧語（「〜でございます」「〜ております」等）を自然に組み合わせて使うこと
・ビジネスメール・報告書・依頼文・議事録など実際の実務場面で使われる表現を中心にすること
・文末表現の偏り禁止：「〜申し上げます」「〜所存です」「〜いたします」「〜させていただきます」「〜てまいります」など、同じ文末表現は文書全体で2回まで。同じ文末を2文連続で使わない
・謙譲語だけに偏らず、読み手・相手（社外の取引先・顧客）の行為への尊敬語（ご覧になる・おっしゃる・お越しになる・ご確認なさる等）も場面に応じて自然に使うこと
{_NO_FILLER_RULE}
・感情描写や登場人物の心理描写は禁止"""
        scene_instruction = "に関するビジネス文書（敬語を用いた実務文）"

    elif is_keigo:
        # 경어 레벨이지만 논술 주제(RSS 뉴스 등) → である 논술체
        style_instruction = f"""【文体】
{_STYLE_RONJUTSU_RULES}
・難解な四字熟語・文語体・古典語・日常では使わない専門語は使わない
{_NO_PROVERB_RULE}"""
        scene_instruction = "に関する解説記事・論説文（である調）"

    else:
        # N2 / N3 / JPT600 / JPT700
        style_instruction = f"""【文体】
・新聞記事・解説記事・寄稿文など、外部に公表する文書形式で書く
・会話文（「〜」と言った／と述べた）は一切使わない
{_STYLE_RONJUTSU_RULES}
{_NO_PROVERB_RULE}"""
        scene_instruction = "に関する解説記事・寄稿文"

    prompt = f"""あなたは日本語教師です。今から{lv['desc']}レベルの学習者向けに読み物を書きます。

【テーマ】「{theme}」{scene_instruction}

【語彙制限 — 絶対厳守】
{lv['vocab']}
※ 上記レベル外の語彙・専門用語・経済用語・政治用語は一切使用禁止
※ 難解な四字熟語・文語体・古典語は使用禁止
※ 宗教・信仰・スピリチュアルに関する表現は使用禁止

【使用する文法パターン】
{lv['grammar']}

【参考例文のレベル感】
{lv['example']}

{style_instruction}

【今日の書き方 — 本日のみの指定】
{seed_lines}

【出力ルール — 全て絶対厳守】
1. 文章のみを出力する（タイトル・ヘッダー・番号・説明・コメント禁止）
2. マークダウン記号（**、##など）は一切使用しない
3. 20文出力する（少なくても多くても禁止）
4. 1行に1文のみ、改行で区切る
5. 各文は必ず「。」で終わること
6. 文が途中で切れることは絶対禁止
7. 会話文・引用符（「」）は一切使わない

今すぐ20文の読み物を書いてください："""

    if ab_mode:
        prompt = f"""あなたは日本語教師です。JLPTの統合理解問題のように、同じテーマについて立場の異なるAとBの2つの意見文を書きます。レベルは{lv['desc']}です。

【テーマ】「{theme}」
【立場の構図】{ab_stance}

【語彙制限 — 絶対厳守】
{lv['vocab']}
※ 上記レベル外の語彙・専門用語は一切使用禁止

【使用する文法パターン】
{lv['grammar']}

【文体】
・AもBもだ・である調で統一する
・会話文・引用符（「」）は一切使わない
・AとBは同じ事実を扱いながら、明確に異なる立場を取ること
・それぞれの最後の1〜2文に、相手の立場への間接的な反論を含めること

【出力ルール — 全て絶対厳守】
1. 1行目に【Aの意見】とだけ書く
2. 2行目からAの意見文を10文書く（1行1文）
3. 次の行に【Bの意見】とだけ書く
4. その後Bの意見文を10文書く（1行1文）
5. 見出し2行以外の各文は必ず「。」で終わること
6. マークダウン記号・番号・タイトル・説明・コメントは一切禁止

今すぐ書いてください："""

    # 학습 포커스(N1급): 문법·관용표현 사용 지시 + 문말 상투구 회피 지시를
    # 두 프롬프트(일반/AB) 공통으로 삽입
    extra_block = ""
    if study_focus:
        _g = [d for k, d, _ in study_focus if k == "문법"]
        _i = [d for k, d, _ in study_focus if k == "관용"]
        extra_block += "【今日の学習項目の候補 — テーマと文脈に自然に合うものだけ使うこと】\n"
        if _g:
            extra_block += ("・N1文法パターンの候補\n"
                            + "".join(f"　　・{x}\n" for x in _g))
        if _i:
            extra_block += ("・慣用表現の候補\n"
                            + "".join(f"　　・{x}\n" for x in _i))
        extra_block += ("・全部使う必要はない。合うものがなければ一つも使わなくてよい\n"
                        "・使う場合は、活用・接続・意味を正確に守ること\n")
    avoid_endings = history.overused_endings()
    if avoid_endings:
        _rlog(f"[문말 회피] 최근 {history.ending_min_runs}회 이상 반복된 표현 회피 지시: "
              + "、".join(avoid_endings))
        extra_block += ("【文末表現の回避 — 直近で繰り返し使われたため使用禁止】\n"
                        "・次の言い回しで文を終えないこと（他の自然な表現に言い換える）：\n"
                        + "".join(f"　　・{p}\n" for p in avoid_endings))
    if extra_block:
        prompt = prompt.replace("【出力ルール", extra_block + "\n【出力ルール")

    temp = _TEMP_LADDER[min(attempt, len(_TEMP_LADDER) - 1)]
    print(f"[온도 사다리] attempt {attempt + 1} → temperature={temp}")
    raw = gemini.generate(prompt, temperature=temp, max_tokens=4096)
    if not raw:
        return []

    raw = re.sub(r"\*+", "", raw)
    raw = re.sub(r"^#+\s*", "", raw, flags=re.MULTILINE)
    lines_by_newline = [l.strip() for l in raw.split("\n") if l.strip()]

    recovered = []
    for line in lines_by_newline:
        parts = re.split(r"(?<=[。！？」』])", line)
        for p in parts:
            p = p.strip()
            if p:
                recovered.append(p)

    raw_lines = recovered if len(recovered) >= len(lines_by_newline) else lines_by_newline

    if len(raw_lines) < 8:
        print(f"[경고] Gemini 응답 줄수 부족 ({len(raw_lines)}줄) — 절단 응답 → 재시도")
        return []

    print(f"Gemini raw output (attempt {attempt + 1}, {len(raw_lines)} lines):")
    for i, l in enumerate(raw_lines, 1):
        print(f"  {i}. {l[:80]}")

    return raw_lines

# ── 문법 검수 ─────────────────────────────────────────
# 글을 쓴 모델(gemini-2.5-flash)이 자기 글을 검수하지 않도록 다른 모델을 먼저 쓴다.
# 성능이 낮은 flash-lite는 검수에 쓰지 않는다.
_PROOFREAD_MODELS = ["gemini-3.5-flash", "gemini-3.6-flash", "gemini-2.5-flash"]
_PROOFREAD_ROUNDS = 3  # 검사 횟수 상한 (검사 → 교정 → 재검사 → 교정 → 재검사)
# 검수기 점검용 오문 — 매번 1개를 섞어 보내고, 이를 못 잡으면 그 검수 결과를 믿지 않는다.
# (모두 과거에 실제로 생성된 오문이다)
_PROOFREAD_CANARIES = [
    "深刻な課題を解決すべくして、主要な国際団体は新しい基準の策定に乗り出した。",
    "大規模な協定の締結には数年を要することが多く、道のりは決して平坦くもなんともない。",
    "保護主義的な姿勢に固執することは、長期的な国益につながるまじきことと言える。",
]

class ProofreadUnavailable(RuntimeError):
    """검수를 실행하지 못했거나 결과를 믿을 수 없음 — 발송하지 않고 실행을 실패 처리한다."""

class Proofreader:
    """문법 검수 의존성. 검수 모델·방식을 바꿀 때는 호출부를 고치는 대신
    이 클래스를 교체(또는 다른 구현을 주입)한다."""

    def __init__(self, gemini: GeminiClient = None, rounds: int = _PROOFREAD_ROUNDS):
        self.gemini = gemini or GeminiClient(models=_PROOFREAD_MODELS)
        self.rounds = rounds

    def _ask(self, prompt: str, count: int) -> list:
        """검수 요청 1회. 형식이 올바른 오류 목록을 반환하고, 아니면 None."""
        raw = self.gemini.generate(prompt, temperature=0.0, max_tokens=12000,
                                   json_output=True, thinking_budget=4096)
        try:
            data = json.loads(raw)
            if data["checked"] != count:
                return None
            return [{"line": int(e["line"]), "wrong": str(e["wrong"]),
                     "corrected": sanitize_text(str(e["corrected"])).strip(),
                     "reason": str(e["reason"])} for e in data["errors"]]
        except (ValueError, TypeError, KeyError):
            return None

    def _find_errors(self, sentences: list, study_focus: list) -> list:
        """문장별 오류 목록. 점검용 오문을 놓치거나 응답이 깨지면 1회 더 시도한다."""
        for canary in random.sample(_PROOFREAD_CANARIES, 2):
            lines = sentences + [canary]
            numbered = "\n".join(f"{i}. {x}" for i, x in enumerate(lines, 1))
            focus = "".join(f"・{d}\n" for _, d, _ in (study_focus or [])) or "・なし\n"
            errors = self._ask(f"""あなたは日本語教材の校正者です。学習者に誤った日本語を教えないことが目的です。
次の番号付きの各文を1文ずつ独立に調べ、明らかな誤りだけを報告してください。

【調べること】
・活用、接続、助詞、呼応の誤り
・文法パターンや慣用表現の、形・意味・使う場面の誤り（実際には使われない言い方を含む）
・語の意味の誤り、主語と述語のねじれ

【報告しないこと】
・文体の好みや、正しい文をより良くするだけの提案
・文の内容や事実関係

【学習項目】次の項目は無理に使われて誤用になりやすいので、特に注意して調べること
{focus}
【修正のしかた】
・文体と意味を保ち、誤りのない自然な1文に直す
・学習項目がその文脈に合わない場合は、その項目を使わない普通の言い方に直す

【文】
{numbered}

【出力形式】次のJSONだけを出力する。誤りがなければerrorsは空の配列にする
{{"checked": 調べた文の総数, "errors": [{{"line": 番号, "wrong": "誤っている部分", "corrected": "修正後の文全体", "reason": "理由（韓国語で短く）"}}]}}""", len(lines))
            if errors is None:
                _rlog("[문법 검수] 응답 없음 또는 형식 오류")
                continue
            if not any(e["line"] == len(lines) for e in errors):
                _rlog(f"[문법 검수] 점검용 오문을 놓침 — 결과를 신뢰하지 않음: {canary}")
                continue
            return [e for e in errors if e["line"] != len(lines)]
        raise ProofreadUnavailable("[중단] 문법 검수를 완료하지 못해 PDF/이메일 전송을 건너뜁니다.")

    def proofread(self, sentences: list, study_focus: list = None) -> list:
        """오류가 하나도 없다고 확인된 본문을 반환. 교정해도 오류가 남으면 빈 리스트."""
        result = list(sentences)
        for round_no in range(1, self.rounds + 1):
            # A/B 제목 줄은 검수 대상이 아니므로 본문 위치만 뽑아 번호를 붙인다
            body = [i for i, x in enumerate(result) if x not in _SECTION_HEADERS]
            errors = self._find_errors([result[i] for i in body], study_focus)
            if not errors:
                _rlog(f"[문법 검수] 통과 ({round_no}회차, {len(body)}문장)")
                return result
            for e in errors:
                _rlog(f"[문법 검수] {round_no}회차 오류: {e['wrong']} → {e['corrected']} ({e['reason']})")
                fixed = e["corrected"]
                if (1 <= e["line"] <= len(body) and "\n" not in fixed and is_japanese(fixed)
                        and len(fixed) >= 10 and _sentence_ends_properly(fixed)):
                    result[body[e["line"] - 1]] = fixed
        _rlog(f"[문법 검수] {self.rounds}회 검사 후에도 오류가 남음 — 이 글은 사용하지 않음")
        return []

# ── 메인 흐름 ─────────────────────────────────────────
def _retry_theme(label: str, tried_titles: set) -> str:
    """재시도용 새 주제를 주제 풀에서 선택 (중복 회피). 호출부 2곳 공용."""
    new_theme = random.choice(_get_topic_pool(label))
    while new_theme in tried_titles and len(tried_titles) < 10:
        new_theme = random.choice(_get_topic_pool(label))
    tried_titles.add(new_theme)
    return new_theme

def fetch_study_lines(label: str, deps: "Deps", force_business: bool = False) -> tuple:
    """
    N3/N4: 주제 풀 → 바로 문장 생성
    N2 이상: NHK RSS → 제목 선택 → 문장 생성
    Gemini 503/안전필터 차단 시 → 다른 주제로 재시도
    deps: 외부 의존성 묶음(Gemini·이력 저장소·뉴스 소스·문법 검수) — 테스트/교체 시 이것만 바꾼다.
    force_business: (경어) 카테고리 전용 — 비즈니스 상황 + 경어 문서 강제.
    경어 발동 경로는 이것 하나뿐이다 (확률 굴림 폐지, 무표기·JPT 레벨은 전부 논술체).
    """
    use_rss = label in RSS_LEVELS
    keigo_business = False

    if force_business:
        selected_title, selected_url = pick_topic(label)
        title_pairs = [(selected_title, selected_url)]
        _rlog(f"[경어 모드] 비즈니스 주제 선택: {selected_title}")
        use_rss = False
        keigo_business = True

    if use_rss:
        title_pairs = deps.news.fetch_titles(
            count=10, used_articles=deps.history.load()["articles"])
        if not title_pairs:
            _rlog("[RSS 실패] 폴백 주제 사용")
            # RSS 폴백은 논술체 생성 경로이므로 논술형 주제로 통일
            fallback = {
                "JLPT N2": "仕事と社会生活", "JPT 600": "仕事と社会生活",
                "JPT 700": "環境と健康",
                "JLPT N1": "経済と社会の動向", "JPT 800": "経済と社会の動向",
                "JLPT N0": "科学技術と政策の課題", "JPT 900": "科学技術と政策の課題",
            }
            theme = fallback.get(label, "社会と生活")
            selected_title, selected_url = theme, ""
            title_pairs = [(theme, "")]
        else:
            selected_title, selected_url = select_title_with_gemini(
                title_pairs, label, deps.gemini)
    elif not keigo_business:
        selected_title, selected_url = pick_topic(label)
        title_pairs = [(selected_title, selected_url)]

    _rlog(f"테마 확정: {selected_title}")

    sentences = []
    tried_titles = {selected_title}

    # 학습 포커스: JLPT N1/N0 = 문법 3 + 관용 2, JPT 800/900 = 문법 3만 (관용 제외).
    # 주제가 정해진 뒤에 고르고, 주제가 바뀌면 다시 고른다.
    study_focus = []
    focus_theme = None

    _MAX_ATTEMPTS = 4
    for attempt in range(_MAX_ATTEMPTS):
        if label in KEIGO_LEVELS and focus_theme != selected_title:
            study_focus = _gemini_study_focus(selected_title, force_business, deps.gemini, deps.history,
                                              include_idiom=label in {"JLPT N1", "JLPT N0"})
            focus_theme = selected_title
        raw_lines = write_story_with_gemini(selected_title, label, deps.gemini, deps.history,
                                            attempt=attempt,
                                            business_doc=keigo_business,
                                            study_focus=study_focus)

        if raw_lines:
            sentences = validate_sentences(raw_lines, label, keigo_doc=keigo_business)
            if sentences:
                sentences = deps.proofreader.proofread(sentences, study_focus)
                if sentences:
                    sentences = validate_sentences(sentences, label, keigo_doc=keigo_business)
            if sentences and study_focus:
                # 사용 개수는 기록만 한다. 미달을 이유로 다시 쓰게 하면 억지 사용(오문)을 부른다.
                used, missing = _focus_usage(sentences, study_focus)
                _rlog(f"[학습 포커스] 사용 {used}/{len(study_focus)}"
                      + (f" (미사용: {', '.join(missing)})" if missing else " — 전부 사용"))
            if sentences:
                used_focus = []
                if study_focus:
                    text = "".join(sentences)
                    used_focus = [item for item in study_focus if item[2] and item[2] in text]
                deps.history.record(used_focus, sentences,
                                    title=selected_title, url=selected_url)
                return selected_title, selected_url, sentences, keigo_business

            if use_rss and len(title_pairs) > 1:
                remaining = [(t, u) for t, u in title_pairs if t not in tried_titles]
                if remaining:
                    selected_title, selected_url = random.choice(remaining)
                    tried_titles.add(selected_title)
                    print(f"[안전필터 차단 의심] 새 제목으로 교체: {selected_title}")
                    continue
        else:
            print("[중단] Gemini 응답 없음 — 다른 주제로 재시도")

        selected_title = _retry_theme(label, tried_titles)
        selected_url = ""
        if force_business:
            keigo_business = True
        _rlog(f"[재시도 {attempt + 1}/{_MAX_ATTEMPTS}] 새 주제: {selected_title}")

    return selected_title, selected_url, sentences, keigo_business

# ── 레벨 선택: 주간 셔플 백 (랜덤성 + 순환 보장) ──────
def _plan_for_date(dt: datetime.date) -> list:
    """해당 날짜의 주 모드에 따른 레벨 plan.
    주 단위 JPT/JLPT 구분은 get_week_of_month 홀짝으로 확정적 (근간 — 불변)."""
    return JPT_PLAN[:] if get_week_of_month(dt) % 2 == 1 else JLPT_PLAN[:]

def _weekly_bag(dt: datetime.date) -> list:
    """그 주 월요일 날짜를 시드로 plan을 셔플한 '이번 주 레벨 순서'.
    같은 주에는 순서가 고정되고, 주가 바뀌면 새로 섞인다 (상태 저장 불필요)."""
    monday = dt - datetime.timedelta(days=dt.weekday())
    bag = _plan_for_date(dt)
    random.Random(monday.toordinal()).shuffle(bag)
    return bag

# ── JLPT 주: 평일 7일 순환제 ─────────────────────────
# 7항목(경어 2 포함)을 'JLPT 주 평일'에만 흐르는 7일 주기로 순환시켜,
# 경어 포함 모든 레벨이 정확히 균등(JLPT 평일 7일당 1회)하고
# 누락 간격에 결정적 상한이 생긴다. 상태 저장 불필요(날짜만으로 결정).
_JLPT_CYCLE_EPOCH = datetime.date(2026, 1, 5)  # 기준 월요일 (고정)

def _jlpt_day_index(dt: datetime.date) -> int:
    """epoch부터 dt 직전까지의 'JLPT 주 평일' 개수 = dt의 순환 위치."""
    count = 0
    d = _JLPT_CYCLE_EPOCH
    one = datetime.timedelta(days=1)
    while d < dt:
        if d.weekday() < 5 and get_week_of_month(d) % 2 == 0:
            count += 1
        d += one
    return count

def _jlpt_block_order(block: int) -> list:
    """7일 블록별 JLPT 레벨 순서. 블록마다 셔플(패턴 고정 방지)하고,
    블록 경계에서 같은 레벨이 연속되면 앞 두 항목을 교환한다."""
    order = JLPT_PLAN[:]
    random.Random(1_000_003 + block).shuffle(order)
    if block > 0:
        prev = JLPT_PLAN[:]
        random.Random(1_000_003 + block - 1).shuffle(prev)
        if order[0] == prev[-1]:
            order[0], order[1] = order[1], order[0]
    return order

def pick_level(today: datetime.date) -> str:
    """레벨 선택.
    - JPT주(홀수 주): 기존 주간 셔플 백 유지 (경어 없음 — 전 레벨 논술체)
    - JLPT주(짝수 주): 평일 7일 순환제 — 경어 포함 7레벨이 정확히 균등 순환
    """
    if get_week_of_month(today) % 2 == 1:
        bag = _weekly_bag(today)
        if len(bag) > 1:
            monday = today - datetime.timedelta(days=today.weekday())
            prev_sunday = monday - datetime.timedelta(days=1)
            prev_bag = _weekly_bag(prev_sunday)
            prev_label = prev_bag[prev_sunday.weekday() % len(prev_bag)]
            if bag[0] == prev_label:
                bag[0], bag[1] = bag[1], bag[0]
        return bag[today.weekday() % len(bag)]
    block, pos = divmod(_jlpt_day_index(today), len(JLPT_PLAN))
    return _jlpt_block_order(block)[pos]

# ── PDF 생성 ───────────────────────────────────────────
def build_pdf(label: str, title: str, url: str,
              lines: list, date_str: str, week_label: str, mode: str):
    font = find_font()
    print(f"Font: {font}")

    pdf = FPDF()
    pdf.set_margins(15, 15, 15)
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_font("JP", fname=font)
    pdf.add_page()

    pdf.set_font("JP", size=18)
    pdf.cell(0, 12, "日本語学習 読み物",
             new_x=XPos.LMARGIN, new_y=YPos.NEXT, align="C")

    pdf.set_font("JP", size=11)
    pdf.cell(0, 8, f"{date_str} | {mode} {week_label}",
             new_x=XPos.LMARGIN, new_y=YPos.NEXT, align="C")
    pdf.ln(3)

    pdf.set_draw_color(160, 160, 160)
    pdf.line(15, pdf.get_y(), 195, pdf.get_y())
    pdf.ln(8)

    pdf.set_fill_color(218, 232, 255)
    pdf.set_font("JP", size=13)
    pdf.cell(0, 9, f"[ {label} ]",
             new_x=XPos.LMARGIN, new_y=YPos.NEXT, fill=True)
    pdf.ln(4)

    pdf.set_font("JP", size=9)
    pdf.set_text_color(120, 120, 120)
    pdf.cell(0, 6, f"テーマ: {title if title else 'NHK News'}",
             new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    if url:
        pdf.cell(0, 5, url[:80], new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_text_color(0, 0, 0)
    pdf.ln(5)

    pdf.set_font("JP", size=11)
    for line in lines:
        if line in _SECTION_HEADERS:
            pdf.ln(2)
            pdf.set_fill_color(234, 240, 255)
            pdf.set_font("JP", size=12)
            pdf.cell(0, 8, line, new_x=XPos.LMARGIN, new_y=YPos.NEXT, fill=True)
            pdf.set_font("JP", size=11)
            pdf.ln(1)
            continue
        pdf.multi_cell(0, 8, line, new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    pdf.output(OUTPUT_PDF)
    print(f"PDF saved: {OUTPUT_PDF} ({len(lines)} lines)")

# ── 이메일 전송 ────────────────────────────────────────
class Mailer:
    """메일 전송 의존성(전송 수단만 담당). SMTP 서버·인증 방식을 바꿀 때는
    호출부를 고치는 대신 이 클래스를 교체(또는 다른 구현을 주입)한다.
    수신자 결정 규칙은 정책이므로 send_email() 쪽에 남겨둔다."""

    def __init__(self, address: str = None, app_password: str = None,
                 host: str = "smtp.gmail.com", port: int = 587):
        self.address = GMAIL_ADDRESS if address is None else address
        self.app_password = GMAIL_APP_PW if app_password is None else app_password
        self.host = host
        self.port = port

    @property
    def configured(self) -> bool:
        """자격증명 누락·플레이스홀더 여부 판정 (호출부 조기 반환용)."""
        if not self.address or not self.app_password:
            print("Email credentials not set — skipping.")
            return False
        if "입력" in str(self.app_password) or len(str(self.app_password)) < 10:
            print("App password placeholder — skipping email.")
            return False
        return True

    def send(self, recipients: list, subject: str, body: str,
             attachment_path: str = None, attachment_name: str = None):
        msg = MIMEMultipart()
        msg["From"] = self.address
        msg["To"] = ", ".join(recipients)
        msg["Subject"] = subject
        msg.attach(MIMEText(body, "plain", "utf-8"))
        if attachment_path:
            with open(attachment_path, "rb") as f:
                part = MIMEBase("application", "octet-stream")
                part.set_payload(f.read())
                encoders.encode_base64(part)
                part.add_header("Content-Disposition",
                                f'attachment; filename="{attachment_name}"')
                msg.attach(part)
        with smtplib.SMTP(self.host, self.port) as server:
            server.starttls()
            server.login(self.address, self.app_password)
            server.send_message(msg)

def send_email(date_str: str, label: str, mode: str, mailer: Mailer):
    """수신자·제목·본문 정책을 정하고 전송 자체는 주입된 mailer에 위임한다."""
    if not mailer.configured:
        return
    if not os.path.exists(OUTPUT_PDF):
        print(f"[오류] PDF 파일 없음: {OUTPUT_PDF} — 이메일 전송 건너뜀.")
        return
    if MANUAL_RUN and not MANUAL_MAIL_TO:
        print("[오류] MANUAL_MAIL_TO 미설정 — 수동 실행 이메일 전송 건너뜀.")
        return
    try:
        if MANUAL_RUN:
            # 수동 실행: secrets.MANUAL_MAIL_TO 단독 수신
            recipients = [MANUAL_MAIL_TO]
        else:
            recipients = [mailer.address]
            for addr in re.split(r"[,;\s]+", EMAIL_RECIPIENTS):
                addr = addr.strip()
                if addr and addr not in recipients:
                    recipients.append(addr)
        _test_tag = " [TEST]" if MANUAL_RUN else ""
        subject = f"[Japanese Study]{_test_tag} {date_str} — {label}"
        # 본문은 기존 형태 유지. 수동 실행 시 테스트 안내 한 줄만 추가
        # (레벨·주제 상세와 생성 로그는 결과 알림 메일 전용)
        body = f"Today's Japanese study material.\nLevel: {label}\nMode: {mode}"
        if MANUAL_RUN:
            body += "\n이 메일은 테스트용 메일 입니다"
        mailer.send(recipients, subject, body,
                    attachment_path=OUTPUT_PDF,
                    attachment_name=f"JPN_{date_str[:10]}.pdf")
        print(f"Email sent → {', '.join(recipients)}")
    except Exception as e:
        print(f"Email failed: {e}")

# ── 의존성 조립 (컴포지션 루트) ────────────────────────
class Deps:
    """생성 파이프라인이 쓰는 외부 의존성 묶음.
    기능 변경 시 함수 본문을 고치는 대신 여기에 주입되는 구현을 교체한다
    (테스트에서는 같은 인터페이스의 대역(stub)을 넣으면 된다)."""

    def __init__(self, gemini: GeminiClient = None,
                 history: StudyHistoryStore = None,
                 news: NewsSource = None,
                 mailer: Mailer = None,
                 proofreader: Proofreader = None):
        self.gemini = gemini or GeminiClient()
        self.history = history or StudyHistoryStore()
        self.news = news or NewsSource()
        self.mailer = mailer or Mailer()
        self.proofreader = proofreader or Proofreader()

# ── 메인 ──────────────────────────────────────────────
def main(deps: Deps = None):
    deps = deps or Deps()
    today = datetime.date.today()
    date_str = today.strftime("%Y-%m-%d (%a)")
    week_num = get_week_of_month(today)

    if week_num % 2 == 1:
        plan = JPT_PLAN[:]
        mode = "JPT"
        week_label = f"Week {week_num} (JPT)"
    else:
        plan = JLPT_PLAN[:]
        mode = "JLPT"
        week_label = f"Week {week_num} (JLPT)"

    force_level = os.environ.get("FORCE_LEVEL", "").strip()
    level_choice = os.environ.get("LEVEL_CHOICE", "").strip()
    all_levels = JPT_PLAN + JLPT_PLAN
    force_business = False

    # 이전 실행 로그/메타 파일 초기화
    for _p in (RUN_LOG_FILE, RUN_META_FILE):
        try:
            open(_p, "w", encoding="utf-8").close()
        except OSError:
            pass

    if MANUAL_RUN and level_choice in all_levels:
        # 수동 실행: 기존 로직 무시하고 지정 레벨 사용 ((경어) 카테고리 포함)
        label = level_choice
        _rlog(f"[수동 실행] 레벨 지정: {label} (주간 로직 무시)")
    elif force_level in all_levels:
        label = force_level
        print(f"[FORCE_LEVEL] {label} 강제 지정")
    else:
        # 주간 셔플 백: 주 모드(JPT/JLPT)는 위에서 확정, 주 안에서만 랜덤 순환
        label = pick_level(today)
    print(f"Today: {label} | {week_label}")

    # ── 생성 모드 확정 (수동/스케줄/FORCE_LEVEL 공통 규칙) ──
    # 경어는 (경어) 카테고리에서만 발동한다.
    # 무표기 레벨(JLPT N1/N0, JPT 800/900 포함)은 전부 통상문서(논술체).
    label, _is_keigo_cat = _split_level(label)
    if _is_keigo_cat:
        force_business = True
        _rlog(f"[경어 카테고리] 기준 레벨 {label} — 비즈니스 상황에서만 경어 문서 생성")

    title, url, sentences, keigo_business = fetch_study_lines(
        label, deps, force_business=force_business)

    if not sentences:
        raise RuntimeError(
            "[중단] 유효한 문장이 없어 PDF/이메일 전송을 건너뜁니다."
        )

    print(f"Lines validated: {len(sentences)}")

    # 실제 생성 결과(keigo_business) 기준 표기: 메일 "…[경어]", PDF 헤더 "…[敬語]"
    mail_label = f"{label}[경어]" if keigo_business else label
    pdf_label = f"{label}[敬語]" if keigo_business else label

    # 실행 정보 블록 기록 → 결과 알림 메일에 첨부 (수동/스케줄 공통)
    _desc = LEVEL_DESC.get(f"{label}(경어)" if keigo_business else label,
                           LEVEL_DESC.get(label, {})).get("desc", label)
    try:
        with open(RUN_META_FILE, "w", encoding="utf-8") as f:
            f.write("\n".join([
                f"지정 레벨    : {level_choice or ('(자동)' if MANUAL_RUN else '(스케줄 자동)')}",
                f"적용 레벨    : {mail_label}",
                f"세부 카테고리 : {_desc}",
                f"모드         : {'비즈니스 경어' if keigo_business else mode}",
                f"주제         : {title}",
            ]) + "\n")
    except OSError:
        pass

    build_pdf(pdf_label, title, url, sentences, date_str, week_label, mode)
    send_email(date_str, mail_label, mode, deps.mailer)
    print("Done!")

if __name__ == "__main__":
    main()
