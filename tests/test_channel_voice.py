"""#309: голос канала живой, но эмоции не проникают в чувствительные форматы."""
from relocant_media.ai.channel_style import (
    CHANNEL_DRAFT_STYLE,
    CHANNEL_STYLE_VERSION,
    writing_instruction,
)
from relocant_media.ai.prompts import DRAFT_SYSTEM


def test_voice_reaches_draft_and_review_prompts() -> None:
    assert CHANNEL_STYLE_VERSION == "ru-local-news-v6"
    assert "редактор, который сам живёт в этом городе" in CHANNEL_DRAFT_STYLE
    assert CHANNEL_DRAFT_STYLE in DRAFT_SYSTEM


def test_voice_starts_with_a_detail_and_preserves_real_conditions() -> None:
    assert "Если вы ездите" not in CHANNEL_DRAFT_STYLE
    assert "Не начинай с «Если вы»" in CHANNEL_DRAFT_STYLE
    assert "Обоснование отбора оставь редакции" in CHANNEL_DRAFT_STYLE
    assert "Условия участия, льгот и ограничений передавай точно" in CHANNEL_DRAFT_STYLE
    assert "решающий момент" in writing_instruction("sport")
    assert "детали программы" in writing_instruction("culture")
    assert "что можно увидеть или услышать" in writing_instruction("events")


def test_voice_keeps_evaluation_grounded_and_bounded() -> None:
    assert "одна короткая оценочная фраза" in CHANNEL_DRAFT_STYLE
    assert "не добавляет факт, совет, причину или обещание" in CHANNEL_DRAFT_STYLE
    assert "оценок и эмоций нет" in CHANNEL_DRAFT_STYLE
    assert "без панибратства" in CHANNEL_DRAFT_STYLE


def test_headline_already_counts_towards_the_format() -> None:
    assert "вместе с заголовком" in CHANNEL_DRAFT_STYLE
    assert "Если факт один" in CHANNEL_DRAFT_STYLE
    assert "новую цену" in writing_instruction("economy")
    assert "где стоят цистерны" in writing_instruction("utilities")
    assert "кто может подать заявку" in writing_instruction("city")
    transport = writing_instruction("transport")
    assert "О начавшихся работах пиши в настоящем времени" in transport
    assert "Раздели проезд и земляные работы" in transport
    assert "Не расширяй границы работ" in transport


def test_sensitive_formats_stay_restrained() -> None:
    for category in ("crime", "accusations", "politics", "law", "medicine", "immigration"):
        tone = writing_instruction(category)
        assert "Сдержанный" in tone or "Деловой" in tone, category


def test_old_ban_on_any_emotion_is_gone() -> None:
    assert "усиления эмоций" not in CHANNEL_DRAFT_STYLE
    assert "без эпитетов" not in writing_instruction("transport")
