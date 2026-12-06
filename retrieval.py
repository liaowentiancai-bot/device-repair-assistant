import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from typing import Literal

from catalog import AlarmMatch, Catalog, normalize_code, normalize_description


# Shared terminology for Chinese queries over English Schneider diagnostic tables.
TERMS = {
    "supply mains underv": ("供电电压偏低", "电压太低", "电压跌落", "电源欠压", "电压下降", "电压下跌", "电压掉下来了"),
    "dc bus overvoltage": ("直流母线过压", "母线电压过高", "制动过急", "负载反拖"),
    "overbraking": ("制动过度", "制动太急", "制动过急", "减速太快", "负载反拖"),
    "overcurrent": ("过电流", "电流过大", "过流", "机械卡滞"),
    "motor overload": ("电机过载", "电机电流过大", "电机负载过重", "电机超载"),
    "motor overspeed": ("电机超速", "电机速度过高", "电机转速超过上限", "电机跑得太快"),
    "igbt overheating": ("igbt过热", "igbt温度太高", "功率模块过热", "功率模块温度过高"),
    "drive overheating": ("变频器过热", "变频器温度太高", "变频器发烫", "温度过高"),
    "input phase loss": ("输入缺相", "供电缺相", "输入少一相", "电源缺相"),
    "output phase loss": ("输出缺相", "电机侧缺相", "输出少一相"),
    "modbus communication": ("modbus通讯中断", "modbus断线", "modbus总线掉线", "modbus连接丢失"),
    "modbus com interrupt": ("modbus通讯中断", "modbus断线", "modbus总线掉线", "modbus连接丢失"),
    "pi feedback": ("pi反馈故障", "反馈值过低", "反馈低于下限"),
    "speed feedback loss": ("速度反馈丢失", "速度反馈没有信号", "测速信号丢失"),
    "auto-tuning": ("自动整定故障", "自整定失败", "自动调谐失败"),
    "ai3 4-20ma loss": ("ai3信号丢失", "模拟量信号丢失", "4到20毫安信号丢失"),
    "process overload": ("工艺过载", "过程负载过高"),
    "motor underload": ("电机欠载", "电机负载太低"),
    "supply mains overvoltage": ("供电过压", "输入电压偏高", "供电电压太高"),
}
STOP = {
    "the", "when", "during", "might", "which", "why", "what", "with", "does", "have", "that", "this",
    "code", "fault", "alarm", "shows", "show", "detected", "drive", "manual", "model", "cause", "causes",
    "报警", "警码", "故障", "可能", "设备", "什么", "如何", "出现", "显示", "意思", "原因", "代码", "手册",
    "你好", "请问", "知道", "变频", "频器", "发生", "情况", "使用", "可以", "是否", "没有",
}


def terms(text: str) -> set[str]:
    tokens = set()
    for part in re.findall(r"[a-z0-9]{2,}|[\u3400-\u9fff]+", text.casefold()):
        if part.isascii():
            tokens.add(part)
        else:
            tokens.update(part[index:index + 2] for index in range(len(part) - 1))
    return tokens - STOP


@dataclass(frozen=True)
class Retrieval:
    kind: Literal["exact", "candidates", "insufficient", "clarify"]
    matches: list[AlarmMatch]
    reason: str = ""
    definitive: bool = False


def resolve(catalog: Catalog, manual_id: str, query: str, *, top_k: int = 3) -> Retrieval:
    manual = catalog.manuals[manual_id]
    entries = catalog.alarms[manual_id]
    query = unicodedata.normalize("NFKC", query)
    normalized = normalize_code(query)
    # Model mentions are distinct from alarm codes and can contradict the selected edition.
    mentioned_models = set(re.findall(r"(?<![A-Z0-9])ATV\s*\d{2,4}(?![A-Z0-9])", normalized))
    if any(model.replace(" ", "") != normalize_code(manual.model).replace(" ", "") for model in mentioned_models):
        return Retrieval("clarify", [], "问题里的设备型号与所选手册不一致，请先核对型号。", definitive=True)
    query_codes = set(re.findall(r"[A-Z0-9]+(?:-[A-Z0-9]+)*", normalized))
    all_known_codes = {code for alarms in catalog.alarms.values() for code in alarms}
    explicit = query_codes & all_known_codes
    if len(explicit) > 1:
        return Retrieval("clarify", [], "问题里有多个报警码，请一次查询一个报警码。", definitive=True)
    if explicit:
        code = next(iter(explicit))
        entry = entries.get(code)
        if entry:
            return Retrieval("exact", [entry], definitive=True)
        return Retrieval("insufficient", [], "所选版本的索引中没有这个报警码。", definitive=True)

    query_terms = terms(query)
    query_compact = normalize_description(query)
    if not query_terms:
        return Retrieval("insufficient", [], "请补充具体的报警码或故障现象。")

    documents = []
    counts = Counter()
    for entry in entries.values():
        heading = entry.excerpt or ""
        heading_lower = heading.casefold()
        aliases = list(entry.keywords)
        for english, chinese in TERMS.items():
            if english in heading_lower:
                aliases.extend(chinese)
        document_terms = terms(f"{heading} {entry.summary}")
        alias_terms = terms(" ".join(aliases))
        searchable_terms = document_terms | alias_terms
        counts.update(searchable_terms)
        documents.append((entry, aliases, alias_terms, searchable_terms))

    ranked = []
    for entry, aliases, alias_terms, searchable_terms in documents:
        overlap = query_terms & searchable_terms
        normalized_aliases = [normalize_description(alias) for alias in aliases]
        matching_phrase = max(
            (len(alias) for alias in normalized_aliases if len(alias) >= 3 and alias in query_compact),
            default=0,
        )
        if len(overlap) < 2 and not matching_phrase:
            continue
        score = sum(
            math.log1p((len(documents) - counts[token] + 0.5) / (counts[token] + 0.5))
            * (2.0 if token in alias_terms else 1.0)
            for token in sorted(overlap)
        ) + min(matching_phrase, 10) * 1.2
        ranked.append((score, entry))
    ranked.sort(key=lambda pair: (-pair[0], pair[1].code))
    if not ranked:
        return Retrieval("insufficient", [], "所选手册的索引里没有找到足够相关的资料。")
    minimum = ranked[0][0] * 0.52
    matches = [entry for score, entry in ranked[:top_k] if score >= minimum]
    return Retrieval("candidates", matches)
