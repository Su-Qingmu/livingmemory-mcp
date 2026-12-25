"""
文本处理器 - 提供统一的分词和文本预处理功能
用于支持 BM25 稀疏检索和记忆内容处理

由上游 AstrBot 插件 core/processors/text_processor.py 复制改造：去除 AstrBot/
插件内部依赖，停用词与 CJK 二元组逻辑内联，保留原有分词行为
(jieba cut_for_search + 中文连续段二字组 + 停用词过滤 + jieba 缺失时降级单字)。
"""

from __future__ import annotations

import asyncio
import re
import string
import warnings
from collections import Counter, OrderedDict
from pathlib import Path

# 标点翻译表是常量，避免每次清洗文本时重新构建
_EN_PUNCT_TABLE = str.maketrans("", "", string.punctuation)
_CN_PUNCT_TABLE = str.maketrans(
    "",
    "",
    (
        "！？｡。＂＃＄％＆＇（）＊＋，－／：；＜＝＞＠［＼］＾＿｀｛｜｝～"
        "｟｠｢｣､、〃《》「」『』【】〔〕〖〗〘〙〚〛〜〝〞〟〰〾〿–—"
        '‛""„‟…‧﹏'
        "·・•●○◎◇◆□■△▲▽▼⊙⊕⊗⊘⊙⊚⊛⊝⊞⊟⊠⊡⊢⊣"
    ),
)

# 上游 core/retrieval/bm25_retriever.py 的 CJK 连续段正则与二元组函数被复制到
# 本模块，避免 kernel 依赖 core 检索层（依赖方向固定为 storage -> kernel）。
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")


_ALNUM_RUN = re.compile(r"[A-Za-z0-9]+")


def with_cjk_bigrams(tokens: list[str], text: str) -> list[str]:
    """在分词结果后追加细粒度匹配词元（索引侧与查询侧同口径）。

    追加三类词元（独立复审 C5 修复）：
    * 中文连续段的相邻二字组（原有行为）；
    * 中文单字（停用词除外）：使两字查询「北京」能命中只含
      「北边和京城」的文本（查询侧同样展开出单字 OR 匹配），
      单字查询也能命中复合词内部；
    * 英文/数字连续段本身：清洗会把 ``hello-world`` 粘成
      ``helloworld``，补回 ``hello`` / ``world`` 后查 ``hello``
      能命中。单字符 ASCII 段不补（与 tokenize 的过滤一致）。
    """
    merged = dict.fromkeys(tokens)
    raw = str(text or "")
    for match in _CJK_RUN.finditer(raw):
        run = match.group(0)
        for char in run:
            if char not in DEFAULT_STOPWORDS:
                merged[char] = None
        for i in range(len(run) - 1):
            merged[run[i : i + 2]] = None
    for match in _ALNUM_RUN.finditer(raw):
        part = match.group(0)
        if len(part) >= 2:
            merged[part] = None
    return list(merged)


# Shared fallback stopword list extracted from upstream
# core/models/default_stopwords.py (unchanged).
DEFAULT_STOPWORDS: frozenset[str] = frozenset(
    {
        # Pronouns
        "我",
        "你",
        "他",
        "她",
        "它",
        "我们",
        "你们",
        "他们",
        "她们",
        "它们",
        "自己",
        "自家",
        "咱",
        "咱们",
        "这",
        "那",
        "这个",
        "那个",
        "这些",
        "那些",
        "哪",
        "哪个",
        "哪些",
        "谁",
        "什么",
        "怎么",
        "怎样",
        "多少",
        # Particles
        "的",
        "了",
        "着",
        "过",
        "地",
        "得",
        "呢",
        "吗",
        "吧",
        "啊",
        "呀",
        "哇",
        "哦",
        "嗯",
        "啦",
        "嘛",
        "呗",
        # Conjunctions
        "和",
        "与",
        "及",
        "以及",
        "或",
        "或者",
        "还是",
        "而",
        "且",
        "并",
        "但",
        "但是",
        "然而",
        "可是",
        "不过",
        "而且",
        "并且",
        "因此",
        "所以",
        "因为",
        "由于",
        "如果",
        "假如",
        "虽然",
        "尽管",
        "除非",
        # Prepositions
        "在",
        "从",
        "向",
        "往",
        "到",
        "由",
        "为",
        "对",
        "关于",
        "按照",
        "根据",
        "通过",
        "经过",
        "沿着",
        "朝",
        "朝着",
        "沿",
        "用",
        "以",
        "按",
        "依",
        "凭",
        "靠",
        "当",
        "于",
        "比",
        # Adverbs
        "很",
        "太",
        "非常",
        "极",
        "十分",
        "最",
        "更",
        "挺",
        "特别",
        "尤其",
        "都",
        "也",
        "还",
        "再",
        "又",
        "就",
        "才",
        "已",
        "曾",
        "已经",
        "正在",
        "将",
        "将要",
        "总是",
        "一直",
        "从来",
        "刚",
        "刚才",
        "马上",
        "立刻",
        "顿时",
        "忽然",
        "突然",
        "渐渐",
        "逐渐",
        "慢慢",
        # Measure words
        "个",
        "只",
        "件",
        "条",
        "张",
        "把",
        "块",
        "片",
        "次",
        "遍",
        "些",
        "点",
        "下",
        "回",
        "趟",
        "番",
        "场",
        "阵",
        "样",
        "种",
        # Interjections
        "哎",
        "唉",
        "哼",
        "嘿",
        "哈",
        # Common low-signal verbs and negatives
        "是",
        "有",
        "没",
        "没有",
        "不",
        "别",
        "莫",
        "勿",
        "非",
        "未",
        "无",
        "成",
        "做",
        "看",
        "说",
        "让",
        "给",
        "被",
        "把",
        "能",
        "会",
        "要",
        "想",
        # Other function words
        "之",
        "所",
        "其",
        "此",
        "该",
        "各",
        "每",
        "某",
        "另",
        "等",
        "等等",
        "如此",
        "这样",
        "那样",
        "如何",
        "多么",
        # Common low-signal nouns/phrases
        "一下",
        "一点",
        "一些",
        "一切",
        "一样",
        "一般",
        "一起",
        "一边",
        "上下",
        "左右",
        "前后",
        "里外",
        "东西",
        "方面",
        "时候",
        "地方",
        "样子",
        "起来",
        "出来",
        "进去",
        "过去",
        "过来",
        "下去",
        "上来",
        # Symbols that can survive in fallback paths
        "、",
        "，",
        "。",
        "！",
        "？",
        "；",
        "：",
        "……",
        "—",
    }
)

jieba = None
JIEBA_AVAILABLE: bool | None = None
JIEBA_RUNTIME_DISABLED = False


def _load_jieba() -> bool:
    """按需导入 jieba；不可用时返回 False，由调用方走降级路径。"""
    global jieba, JIEBA_AVAILABLE
    if JIEBA_AVAILABLE is not None:
        return JIEBA_AVAILABLE
    try:
        import jieba as _jieba

        jieba = _jieba
        JIEBA_AVAILABLE = True
    except ImportError:
        JIEBA_AVAILABLE = False
    return JIEBA_AVAILABLE


class TextProcessor:
    """
    文本处理器

    提供统一的文本分词、清洗、停用词过滤等功能。
    主要用于:
    1. 记忆存储时的内容分词
    2. 用户查询时的查询分词
    3. BM25 算法的词频统计
    """

    # Built-in fallback stopwords (upstream default list, inlined).
    DEFAULT_STOPWORDS = DEFAULT_STOPWORDS

    def __init__(
        self,
        stopwords_dir: str | None = None,
        tokenizer: str = "jieba",
    ):
        """
        初始化文本处理器

        Args:
            stopwords_dir: 停用词目录路径。独立包内未实现远程停用词下载，
                          仅保留参数以兼容上游调用约定。
            tokenizer: ``jieba``（默认，词级中文分词）或 ``builtin``
                （内置单字/英文词元，不导入 jieba）
        """
        self.stopwords: set[str] = set()
        self.custom_words: set[str] = set()
        self.stopwords_dir = stopwords_dir
        self.tokenizer = tokenizer if tokenizer in ("jieba", "builtin") else "jieba"

        # 仅在词级分词器下检查/加载 jieba；builtin 模式保持零导入
        if self.tokenizer == "jieba" and not _load_jieba():
            warnings.warn(
                "jieba 库未安装,中文分词将受限。建议安装: pip install jieba",
                UserWarning,
            )

        # 使用默认停用词
        self.stopwords = set(self.DEFAULT_STOPWORDS)

        # 查询分词缓存：重复请求复用；停用词/自定义词变化时整体失效。
        self._token_cache: OrderedDict[tuple[str, bool], tuple[str, ...]] = (
            OrderedDict()
        )
        self._token_cache_limit = 128

    def _invalidate_token_cache(self) -> None:
        self._token_cache.clear()

    async def warmup_async(self) -> None:
        """在后台线程预热 jieba 前缀词典，避免首条消息召回时阻塞事件循环。"""
        if (
            self.tokenizer != "jieba"
            or JIEBA_RUNTIME_DISABLED
            or not _load_jieba()
            or jieba is None
        ):
            return
        if getattr(getattr(jieba, "dt", None), "initialized", False):
            return
        try:
            await asyncio.to_thread(jieba.initialize)
        except Exception:
            # 预热失败不阻断初始化；真正分词时仍按既有降级路径处理。
            pass

    async def async_init(self) -> None:
        """异步初始化；独立包内仅预热分词词典（停用词目录未实现下载）。"""
        await self.warmup_async()

    def tokenize(self, text: str, remove_stopwords: bool = True) -> list[str]:
        """
        对单个文本进行分词

        处理流程:
        1. 文本清洗 (去除URL、标点、多余空格)
        2. 分词 (使用jieba或简单空格分词)
        3. 停用词过滤 (可选)

        Args:
            text: 待分词的文本
            remove_stopwords: 是否移除停用词

        Returns:
            分词结果列表
        """
        if not text or not text.strip():
            return []

        # 1. 清洗文本
        cleaned_text = self._clean_text(text)

        if not cleaned_text:
            return []

        # 2. 分词
        tokens = self._segment(cleaned_text)

        # 3. 过滤停用词和无效token
        filtered_tokens = []
        for token in tokens:
            # 跳过空token
            if not token or token.isspace():
                continue

            # 跳过纯标点
            if all(not c.isalnum() for c in token):
                continue

            # 跳过单字符的数字或字母（保留单字符的中文）
            if len(token) == 1 and token.isascii():
                continue

            # 停用词过滤
            if remove_stopwords and token in self.stopwords:
                continue

            filtered_tokens.append(token)

        return filtered_tokens

    def tokenize_batch(
        self, texts: list[str], remove_stopwords: bool = True
    ) -> list[list[str]]:
        """
        批量分词

        Args:
            texts: 文本列表
            remove_stopwords: 是否移除停用词

        Returns:
            分词结果列表的列表
        """
        return [self.tokenize(text, remove_stopwords) for text in texts]

    async def tokenize_async(
        self, text: str, remove_stopwords: bool = True
    ) -> list[str]:
        """异步分词：将 CPU 密集型 jieba 分词卸载到线程池，避免阻塞事件循环。

        查询分词结果按 (text, remove_stopwords) 做 LRU 缓存。
        """
        # Long context-expanded queries rarely repeat and can displace short queries.
        if len(text) > 2000:
            return await asyncio.to_thread(self.tokenize, text)

        key = (text, remove_stopwords) if remove_stopwords else (text, False)
        cached = self._token_cache.get(key)
        if cached is not None:
            self._token_cache.move_to_end(key)
            return list(cached)

        tokens = await asyncio.to_thread(self.tokenize, text, remove_stopwords)
        cache_key = (text, remove_stopwords)
        self._token_cache[cache_key] = tuple(tokens)
        self._token_cache.move_to_end(cache_key)
        if len(self._token_cache) > self._token_cache_limit:
            self._token_cache.popitem(last=False)
        return tokens

    def load_stopwords(self, stopwords_path: str) -> set[str]:
        """
        加载停用词表（同步实现；上游为 aiofiles 异步版）

        文件格式: 每行一个停用词,支持 # 开头的注释行

        Args:
            stopwords_path: 停用词文件路径

        Returns:
            加载到的停用词集合

        Raises:
            FileNotFoundError: 文件不存在
            OSError: 文件读取错误
        """
        path = Path(stopwords_path)

        if not path.exists():
            raise FileNotFoundError(f"停用词文件不存在: {stopwords_path}")

        try:
            stopwords: set[str] = set()
            with open(path, encoding="utf-8") as f:
                for line in f:
                    word = line.strip()
                    if word and not word.startswith("#"):
                        stopwords.add(word)

            self.stopwords.update(stopwords)
            self._invalidate_token_cache()
            return stopwords

        except OSError as e:
            raise OSError(f"读取停用词文件失败: {e}") from e

    def add_custom_words(self, words: list[str]):
        """
        添加自定义词汇到jieba词典

        用于添加领域特定词汇,提高分词准确性

        Args:
            words: 自定义词列表
        """
        clean_words = [word for word in words if isinstance(word, str) and word.strip()]
        if self.tokenizer == "builtin":
            # 内置分词器没有词典，仅记录自定义词供统计/展示使用
            self.custom_words.update(clean_words)
            self._invalidate_token_cache()
            return
        if not _load_jieba():
            warnings.warn("jieba 未安装,无法添加自定义词汇", UserWarning)
            return

        failed_words: list[str] = []
        for word in clean_words:
            try:
                jieba.add_word(word)
            except Exception as e:
                failed_words.append(word)
                warnings.warn(
                    f"jieba 添加自定义词失败，已跳过词语 {word!r}: {e}",
                    UserWarning,
                )
                continue
            self.custom_words.add(word)

        if failed_words:
            warnings.warn(
                f"已跳过 {len(failed_words)} 个无法添加到 jieba 的自定义词",
                UserWarning,
            )
        self._invalidate_token_cache()

    def add_stopwords(self, words: list[str]):
        """
        添加自定义停用词

        Args:
            words: 停用词列表
        """
        self.stopwords.update(words)
        self._invalidate_token_cache()

    def remove_stopwords_from_list(self, words: list[str]):
        """
        从停用词表中移除指定词

        Args:
            words: 要移除的词
        """
        for word in words:
            self.stopwords.discard(word)
        self._invalidate_token_cache()

    def get_word_freq(self, texts: list[str]) -> dict[str, int]:
        """
        统计词频

        Args:
            texts: 文本列表

        Returns:
            {词: 频次} 字典,按频次降序排列
        """
        all_tokens: list[str] = []

        # 对所有文本分词
        for text in texts:
            tokens = self.tokenize(text, remove_stopwords=True)
            all_tokens.extend(tokens)

        # 统计词频
        word_freq = Counter(all_tokens)

        # 转换为字典并按频次降序排列
        return dict(word_freq.most_common())

    def _clean_text(self, text: str) -> str:
        """
        清洗文本

        处理步骤:
        1. 移除 URL
        2. 移除 @mentions 和 #hashtags
        3. 移除英文标点
        4. 移除中文标点
        5. 移除多余空格

        Args:
            text: 原始文本

        Returns:
            清洗后的文本
        """
        # 1. 移除 URL
        text = re.sub(r"http[s]?://\S+", "", text)
        text = re.sub(r"www\.\S+", "", text)

        # 2. 移除 @mentions 和 #hashtags (常见于社交媒体)
        text = re.sub(r"@\w+", "", text)
        text = re.sub(r"#\w+", "", text)

        # 3. 移除英文标点
        text = text.translate(_EN_PUNCT_TABLE)

        # 4. 移除中文标点
        text = text.translate(_CN_PUNCT_TABLE)

        # 5. 移除多余空格,保留单个空格
        text = " ".join(text.split())

        return text.strip()

    def _segment(self, text: str) -> list[str]:
        """
        对文本进行分词

        根据文本内容自动选择分词策略:
        - 包含中文: 使用 jieba 分词
        - 纯英文/数字: 按空格分词

        Args:
            text: 待分词文本

        Returns:
            分词列表
        """
        if not text:
            return []

        # 检查是否包含中文
        has_chinese = any("\u4e00" <= char <= "\u9fff" for char in text)

        use_jieba = (
            has_chinese
            and self.tokenizer == "jieba"
            and not JIEBA_RUNTIME_DISABLED
            and _load_jieba()
        )
        if use_jieba:
            # 使用 jieba 分词 (搜索模式,适合检索)
            try:
                tokens = list(jieba.cut_for_search(text))
            except Exception as e:
                warnings.warn(
                    f"jieba 分词初始化失败，已降级为内置中文分词: {e}",
                    UserWarning,
                )
                self._disable_jieba_runtime()
                tokens = self._fallback_segment(text)
        else:
            # 按空格分词 (适用于英文或 jieba 不可用时)
            tokens = self._fallback_segment(text)

        return tokens

    @staticmethod
    def _disable_jieba_runtime() -> None:
        global JIEBA_RUNTIME_DISABLED
        JIEBA_RUNTIME_DISABLED = True

    @staticmethod
    def _fallback_segment(text: str) -> list[str]:
        """非 jieba 路径：中文逐单字、英文/数字按连续段切分（上游降级行为）。"""
        tokens: list[str] = []
        buffer: list[str] = []

        def flush_buffer():
            if buffer:
                tokens.append("".join(buffer))
                buffer.clear()

        for char in text:
            if "\u4e00" <= char <= "\u9fff":
                flush_buffer()
                tokens.append(char)
                continue
            if char.isspace():
                flush_buffer()
                continue
            buffer.append(char)

        flush_buffer()
        return tokens

    def is_stopword(self, word: str) -> bool:
        """
        检查词是否为停用词

        Args:
            word: 待检查的词

        Returns:
            是否为停用词
        """
        return word in self.stopwords

    def filter_stopwords(self, tokens: list[str]) -> list[str]:
        """
        从分词列表中过滤停用词

        Args:
            tokens: 分词列表

        Returns:
            过滤后的分词列表
        """
        return [token for token in tokens if token not in self.stopwords]

    def preprocess_for_bm25(self, text: str) -> str:
        """Preprocess text for BM25 FTS5 indexing with CJK bigrams.

        Args:
            text: Raw text to tokenize and expand.

        Returns:
            Space-separated tokens including CJK character bigrams.
        """
        tokens = self.tokenize(text, remove_stopwords=True)
        return " ".join(with_cjk_bigrams(tokens, text))


# 便捷函数
def create_text_processor(
    stopwords_path: str | None = None,
    custom_words: list[str] | None = None,
    additional_stopwords: list[str] | None = None,
) -> TextProcessor:
    """
    创建文本处理器的便捷函数

    Args:
        stopwords_path: 停用词文件路径
        custom_words: 自定义词汇列表 (添加到jieba词典)
        additional_stopwords: 额外的停用词列表
    """
    processor = TextProcessor(stopwords_path)

    if custom_words:
        processor.add_custom_words(custom_words)

    if additional_stopwords:
        processor.add_stopwords(additional_stopwords)

    return processor
