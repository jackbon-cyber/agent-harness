# examples/book_adapter.py
"""图书检索系统接入示例：把 bookshop-eval 的能力包成标准 ToolSpec 插件。

复用来源（bookshop-eval，见其 docs/PRODUCTION_STATUS.md 已验证清单）：
- agent/tools.py 的 *_books 检索能力模式（纯 async 函数 + Schema）；
- agent/graph.py 的 Supervisor/Worker 分工 → 在底座中对应 SubAgent 委派；
- agent/memory.py 的历史加载 → 对应底座 SessionStore 事件恢复；
- common/security.py 鉴权 → 对应 server 的 Bearer Token 门禁。

本文件是「接入适配层」，不复制 bookshop 代码：真实接入时把下方
search_books_impl 替换为对图书服务（DB/向量库）的真实调用即可，
底座的治理链（校验/超时/审计/审批）自动生效。
"""
from __future__ import annotations

from typing import Any

from agent_harness.tools import Plugin, ToolSpec

SEARCH_BOOKS = "search_books"
GET_BOOK_DETAIL = "get_book_detail"


async def search_books_impl(keyword: str = "", category_id: int = 0, limit: int = 8) -> list[dict[str, Any]]:
    """接入点：替换为真实图书库查询（bookshop repositories /books 片段）。

    未接真实库时返回空列表是诚实的「无结果」，禁止在此伪造书籍数据。
    """
    raise NotImplementedError("请接入真实图书检索实现（见模块 docstring）")


async def get_book_detail_impl(book_id: int) -> dict[str, Any]:
    raise NotImplementedError("请接入真实图书详情实现")


def book_plugin(
    search_impl: Any = None,
    detail_impl: Any = None,
) -> Plugin:
    """组装图书插件；impl 可注入（真实服务或测试桩），默认未实现会明确报错而非伪造结果。"""
    return Plugin(
        name="bookshop",
        tools=[
            ToolSpec(
                name=SEARCH_BOOKS,
                description="按关键词/分类检索图书，返回候选列表（标题/作者/评分）",
                parameters={
                    "type": "object",
                    "properties": {
                        "keyword": {"type": "string", "description": "关键词，可空"},
                        "category_id": {"type": "integer", "description": "分类ID，0 表示不限"},
                        "limit": {"type": "integer", "description": "返回上限"},
                    },
                    "required": [],
                },
                func=search_impl or search_books_impl,
            ),
            ToolSpec(
                name=GET_BOOK_DETAIL,
                description="按 book_id 获取图书详情",
                parameters={
                    "type": "object",
                    "properties": {"book_id": {"type": "integer", "description": "图书ID"}},
                    "required": ["book_id"],
                },
                func=detail_impl or get_book_detail_impl,
            ),
        ],
    )
