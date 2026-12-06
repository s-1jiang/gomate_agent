import re

from app.security.prompting import before_request

CONFIRMATION = re.compile(
    r"(?:对|对的|是|是的|嗯|嗯嗯|好|好的|好啊|好呀|可以|行|没错|没问题|继续|"
    r"就这样|按你说的来|就按这个来|就按你说的)(?:[，。！!、\s]*)"
)


def focus_latest_exchange(prompt, user_text, previous_user_texts):
    """Bind a bare acknowledgement to the closest exchange, not an old map result."""
    if not CONFIRMATION.fullmatch(user_text.strip()) or not previous_user_texts:
        return prompt, user_text, previous_user_texts
    latest_request = next(
        (
            text
            for text in reversed(previous_user_texts)
            if not CONFIRMATION.fullmatch(text.strip())
        ),
        previous_user_texts[-1],
    )
    latest_reply = next(
        (message.content for message in reversed(prompt[:-1]) if message.role == "assistant"),
        "",
    )
    focused = before_request(
        prompt,
        "latest_exchange",
        {
            "user_request": latest_request,
            "assistant_reply": latest_reply,
            "user_confirmation": user_text,
        },
    )
    # Only real user text supplies hard constraints. An assistant's suggested time or
    # transport option is not made explicit merely by a generic acknowledgement.
    return focused, latest_request, ()
