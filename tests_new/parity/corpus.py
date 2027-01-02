"""Deterministic same-source parity corpus (W2c, ADR-015 / ADR-029).

Generates a synthetic memory corpus plus one query per document across the
frozen categories (Chinese / Chinese-English mixed / in-session anaphora).
The same documents are loaded into the new service and into the upstream
legacy BM25 driver, and the same queries run on every route, so the
Recall@5 numbers are comparable across routes and against the legacy side.

Honesty note on the口径: this is a synthetic, programmatically generated
fixture.  Each query is a paraphrase template built from the target
document's distinctive facts (person / place / item / code), not a copy of
the document text, and the expected hit is the source document.  The numbers
therefore measure route wiring and ranking regression on a controlled
corpus - they are not a semantic-quality claim about a real embedding model
or real user memories.  Anaphora queries carry a pronoun plus the
distinctive content words a follow-up question would repeat; no coreference
resolution is being measured.
"""

from __future__ import annotations

import random
from dataclasses import dataclass

CATEGORIES = ("chinese", "mixed", "anaphora")

_PEOPLE = (
    "苏清沐",
    "符蕴道",
    "林小满",
    "陈默",
    "周子航",
    "吴桐",
    "郑好",
    "王小明",
    "李雷",
    "韩梅梅",
    "赵雪",
    "刘洋",
    "孙悦",
    "胡可",
    "郭峰",
    "何静",
    "罗翔",
    "梁实秋",
    "宋词",
    "唐果",
)
_PLACES = (
    "南通理工学院图书馆",
    "滨江公园",
    "市立医院",
    "老火车站",
    "大学城食堂",
    "海边灯塔",
    "山顶观景台",
    "老街茶馆",
    "社区活动中心",
    "科技馆",
    "植物园温室",
    "河边步道",
    "旧书市场",
    "体育馆",
    "天文台",
    "渔港码头",
    "竹林小径",
    "陶艺工坊",
    "天桥夜市",
    "湖心亭",
)
_ITEMS = (
    ("三体小说", "santi novel"),
    ("机械键盘", "mechanical keyboard"),
    ("天文望远镜", "telescope"),
    ("登山背包", "hiking backpack"),
    ("手冲咖啡壶", "coffee kettle"),
    ("无线耳机", "wireless earbuds"),
    ("油画颜料", "oil paints"),
    ("围棋棋盘", "go board"),
    ("航模飞机", "model plane"),
    ("陶土花瓶", "clay vase"),
    ("皮质笔记本", "leather notebook"),
    ("折叠自行车", "folding bike"),
    ("复古相机", "vintage camera"),
    ("瑜伽垫", "yoga mat"),
    ("智能手表", "smart watch"),
    ("木吉他", "acoustic guitar"),
    ("无人机", "drone"),
    ("拼图", "jigsaw puzzle"),
    ("保温杯", "thermos cup"),
    ("台灯", "desk lamp"),
)
_ACTIONS = (
    "借阅",
    "预订",
    "维修",
    "购买",
    "寄存",
    "试用",
    "归还",
    "展示",
    "修理",
    "订购",
)
_DETAILS = (
    "约定周五下午归还",
    "需要提前一天确认",
    "价格比上次便宜了二十元",
    "工作人员说下周才有货",
    "记得带上身份证件",
    "已经付了定金",
    "下次去要带充电线",
    "保修期还剩三个月",
    "可以免费更换一次",
    "需要填写登记表",
)


@dataclass(frozen=True, slots=True)
class ParityDoc:
    index: int
    text: str
    topics: tuple[str, ...]
    key_facts: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ParityQuery:
    query: str
    category: str
    doc_index: int


def generate_corpus(
    n_docs: int = 200, *, seed: int = 20261225
) -> tuple[tuple[ParityDoc, ...], tuple[ParityQuery, ...]]:
    """Build ``n_docs`` documents and one query per document, deterministically.

    Person/place/item/action combinations are sampled without replacement
    from the seeded RNG, so every document has a distinctive fact triple and
    the fixture is exactly reproducible.
    """
    if n_docs < 1:
        raise ValueError("n_docs must be >= 1")
    rng = random.Random(seed)
    combos = [
        (person, place, item, action)
        for person in _PEOPLE
        for place in _PLACES
        for item in _ITEMS
        for action in _ACTIONS
    ]
    rng.shuffle(combos)
    if n_docs > len(combos):
        raise ValueError(f"corpus space too small for n_docs={n_docs}")
    docs: list[ParityDoc] = []
    queries: list[ParityQuery] = []
    seen_queries: set[str] = set()
    for index in range(n_docs):
        person, place, (item_zh, item_en), action = combos[index]
        detail = _DETAILS[index % len(_DETAILS)]
        code = f"LM-{1000 + index}"
        text = (
            f"{person}在{place}{action}了{item_zh}（{item_en}），编号{code}，{detail}。"
        )
        docs.append(
            ParityDoc(
                index=index,
                text=text,
                topics=(place, item_zh),
                key_facts=(
                    f"{person}在{place}{action}{item_zh}",
                    f"{item_zh}编号{code}，{detail}",
                ),
            )
        )
        category = CATEGORIES[index % len(CATEGORIES)]
        if category == "chinese":
            query = f"{person}在{place}{action}的{item_zh}是什么情况"
        elif category == "mixed":
            query = f"{person} mentioned {item_en} at {place} 的记录编号"
        else:
            pronoun = "他" if index % 2 == 0 else "她"
            query = (
                f"{pronoun}上次说在{place}{action}的那个{item_zh}，"
                f"{detail}的那件后来怎么样了"
            )
        if query in seen_queries:
            # Anaphora queries omit the person and can collide when another
            # document shares place/item/action; naming the person is the
            # natural disambiguation a follow-up question would use.
            query = f"{person}上次说在{place}{action}的那个{item_zh}后来怎么样了"
        seen_queries.add(query)
        queries.append(ParityQuery(query=query, category=category, doc_index=index))
    return tuple(docs), tuple(queries)
