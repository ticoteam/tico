import pytest
from pydantic import ValidationError

from backend import models, models_tasks


def test_notes_and_messages_accept_long_prose():
    text = " ".join(["Technical details and context."] * 150)
    assert models.QuarantineClear(note=text).note == text
    assert models.HarnessActionReport(state="failed", message=text).message == text
    assert models.OnboardingAnswers(pains_text=text).pains_text == text
    assert models_tasks.OkUse(subject="task:t1", content={}, note=text).note == text
    assert models_tasks.TaskPageAttach(requirement="Review", page="page:p1", note=text).note == text
    title = "A longer changelog title with more context about what changed for the people who use this feature"
    assert models.ChangelogPost(title=title, bullets=["The change."]).title == title


@pytest.mark.parametrize(
    ("model", "field", "extra"),
    [
        (models.LearnedAdd, "text", {}),
        (models.LearnedEdit, "text", {}),
        (models.StatusUpdate, "focus", {}),
        (models.AssistantMorning, "body", {"for": "ana"}),
    ],
)
def test_prompt_prose_accepts_up_to_eight_thousand_characters(model, field, extra):
    text = "a" * 8000
    assert getattr(model.model_validate({**extra, field: text}), field) == text
    with pytest.raises(ValidationError, match="string_too_long"):
        model.model_validate({**extra, field: text + "a"})
