# scripts/probe_deepagents.py
"""deepagents 真实创建探针：用 FakeListChatModel 离线验证 create_deep_agent 可用。"""
from deepagents import create_deep_agent
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.tools import tool


@tool
def get_time() -> str:
    """获取当前时间"""
    return "2027-01-01T12:00:00Z"


def main() -> None:
    model = FakeListChatModel(responses=["hello from deepagent"])
    agent = create_deep_agent(model=model, tools=[get_time], system_prompt="You are helpful.")
    print("deepagent created:", type(agent).__name__)
    print("has ainvoke:", hasattr(agent, "ainvoke"))
    print("has astream:", hasattr(agent, "astream"))


if __name__ == "__main__":
    main()
