import re

PREVIOUS_REQUEST = frozenset(
    {
        "我刚刚问什么",
        "我刚刚问了什么",
        "我刚才问什么",
        "我刚才问了什么",
        "我刚才问你什么",
        "我上一条问的是什么",
        "我上一条消息是什么",
        "上一条消息是什么",
    }
)


def recall_previous_request(history):
    current = re.sub(r"[\s？?。！!]+", "", history[-1]["content"])
    if current not in PREVIOUS_REQUEST:
        return None
    previous = next(
        (item["content"] for item in reversed(history[:-1]) if item["role"] == "user"), None
    )
    return f"你上一条问的是：“{previous}”。" if previous else "这是这个会话里的第一条提问。"
