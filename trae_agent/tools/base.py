# Copyright (c) 2025 ByteDance Ltd. and/or its affiliates
# SPDX-License-Identifier: MIT

"""
工具和工具调用的基类模块。

本模块定义了所有工具的基础架构,包括:
- Tool: 所有工具的抽象基类
- ToolExecutor: 管理和执行工具调用的执行器
- ToolCall: 表示解析后的工具调用
- ToolResult: 表示工具执行结果
- ToolParameter: 工具参数定义
- ToolExecResult: 工具执行的中间结果

工具架构设计:
    每个工具都必须:
    1. 继承Tool抽象基类
    2. 实现get_name(), get_description(), get_parameters(), execute()
    3. 提供符合JSON Schema格式的工具定义
    4. 处理错误情况并返回ToolExecResult

工具执行流程:
    LLM生成工具调用 -> ToolExecutor解析调用 -> 调用对应的Tool.execute()
    -> 返回ToolExecResult -> 转换为ToolResult -> 反馈给LLM
"""

import asyncio
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from functools import cached_property
from typing import TypeAlias, override

ParamSchemaValue: TypeAlias = str | list[str] | bool | dict[str, object]
Property: TypeAlias = dict[str, ParamSchemaValue]


class ToolError(Exception):
    """工具错误的基类异常。"""

    def __init__(self, message: str):
        super().__init__(message)
        self.message: str = message


@dataclass
class ToolExecResult:
    """
    工具执行的中间结果。

    这是工具execute()方法返回的原始结果,包含:
    - output: 标准输出内容
    - error: 错误信息(如果有)
    - error_code: 错误代码,0表示成功
    """

    output: str | None = None
    error: str | None = None
    error_code: int = 0


@dataclass
class ToolResult:
    """
    工具执行的最终结果。

    包含返回给LLM的完整工具执行结果:
    - call_id: 调用ID,用于匹配LLM的请求
    - name: 工具名称
    - success: 是否成功执行
    - result: 执行结果内容
    - error: 错误信息(如果失败)
    - id: OpenAI特定的工具调用ID
    """

    call_id: str
    name: str
    success: bool
    result: str | None = None
    error: str | None = None
    id: str | None = None


# 工具调用的参数类型定义
ToolCallArguments = dict[str, str | int | float | dict[str, object] | list[object] | None]


@dataclass
class ToolCall:
    """
    表示解析后的工具调用。

    包含LLM请求执行的具体工具信息:
    - name: 工具名称
    - call_id: 调用ID,用于关联结果
    - arguments: 传递给工具的参数
    - id: 可选的OpenAI工具调用ID
    """

    name: str
    call_id: str
    arguments: ToolCallArguments = field(default_factory=dict)
    id: str | None = None

    @override
    def __str__(self) -> str:
        return f"ToolCall(name={self.name}, arguments={self.arguments}, call_id={self.call_id}, id={self.id})"


@dataclass
class ToolParameter:
    """
    工具参数定义。

    用于生成工具的JSON Schema定义:
    - name: 参数名称
    - type: 参数类型 (string, integer, boolean, array, object等)
    - description: 参数描述,供LLM理解参数用途
    - enum: 可选的枚举值列表
    - items: 数组元素的类型定义
    - required: 是否为必需参数
    """

    name: str
    type: str | list[str]
    description: str
    enum: list[str] | None = None
    items: dict[str, object] | None = None
    required: bool = True


class Tool(ABC):
    """
    所有工具的抽象基类。

    具体工具(如BashTool, TextEditorTool)必须继承此类并实现:
    - get_name(): 返回工具名称
    - get_description(): 返回工具描述
    - get_parameters(): 返回参数定义列表
    - execute(): 执行工具逻辑

    工具设计原则:
    1. 每个工具应该是单一职责的
    2. 参数设计要符合JSON Schema规范
    3. execute()应该是异步的,支持并发执行
    4. 需要正确处理资源释放,实现close()方法
    """

    def __init__(self, model_provider: str | None = None):
        """
        初始化工具。

        Args:
            model_provider: 模型提供商名称,用于确定参数格式(如OpenAI需要特殊处理)
        """
        self._model_provider = model_provider

    @cached_property
    def model_provider(self) -> str | None:
        """获取模型提供商。"""
        return self.get_model_provider()

    @cached_property
    def name(self) -> str:
        """获取工具名称。"""
        return self.get_name()

    @cached_property
    def description(self) -> str:
        """获取工具描述。"""
        return self.get_description()

    @cached_property
    def parameters(self) -> list[ToolParameter]:
        """获取工具参数列表。"""
        return self.get_parameters()

    def get_model_provider(self) -> str | None:
        """获取模型提供商。"""
        return self._model_provider

    @abstractmethod
    def get_name(self) -> str:
        """获取工具名称,子类必须实现。"""
        pass

    @abstractmethod
    def get_description(self) -> str:
        """获取工具描述,子类必须实现。"""
        pass

    @abstractmethod
    def get_parameters(self) -> list[ToolParameter]:
        """获取工具参数列表,子类必须实现。"""
        pass

    @abstractmethod
    async def execute(self, arguments: ToolCallArguments) -> ToolExecResult:
        """
        执行工具的核心逻辑,子类必须实现。

        Args:
            arguments: 工具调用参数,来自LLM的解析结果

        Returns:
            ToolExecResult: 包含执行结果的中间格式

        注意:
            - 如果执行成功,设置error_code=0,output为结果
            - 如果执行失败,设置error_code非0,error为错误信息
        """
        pass

    def json_definition(self) -> dict[str, object]:
        """获取工具的完整JSON定义,用于注册到LLM。"""
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.get_input_schema(),
        }

    def get_input_schema(self) -> dict[str, object]:
        """
        获取工具参数的JSON Schema格式。

        这个schema用于告诉LLM如何调用此工具。
        支持OpenAI的strict模式和其他提供商的格式。

        Schema结构:
        {
            "type": "object",
            "properties": {...},
            "required": [...],
            "additionalProperties": false  // 仅OpenAI需要
        }
        """
        schema: dict[str, object] = {
            "type": "object",
        }

        properties: dict[str, Property] = {}
        required: list[str] = []

        for param in self.parameters:
            param_schema: Property = {
                "type": param.type,
                "description": param.description,
            }

            # OpenAI strict模式要求所有参数都在required中
            # 可选参数需要标记为nullable类型
            if self.model_provider == "openai":
                required.append(param.name)
                if not param.required:
                    current_type = param_schema["type"]
                    if isinstance(current_type, str):
                        param_schema["type"] = [current_type, "null"]
                    elif isinstance(current_type, list) and "null" not in current_type:
                        param_schema["type"] = list(current_type) + ["null"]
            elif param.required:
                required.append(param.name)

            if param.enum:
                param_schema["enum"] = param.enum

            if param.items:
                param_schema["items"] = param.items

            # OpenAI需要为嵌套对象添加additionalProperties: false
            if self.model_provider == "openai" and param.type == "object":
                param_schema["additionalProperties"] = False

            properties[param.name] = param_schema

        schema["properties"] = properties
        if len(required) > 0:
            schema["required"] = required

        # OpenAI顶层schema也需要additionalProperties: false
        if self.model_provider == "openai":
            schema["additionalProperties"] = False

        return schema

    async def close(self):
        """
        确保任务完成前正确释放工具资源。

        子类可以重写此方法以清理专属资源。
        默认实现返回None。
        """
        return None


class ToolExecutor:
    """
    管理和执行工具调用的执行器。

    负责:
    1. 维护工具注册表
    2. 解析和路由工具调用到对应工具
    3. 支持并行和串行两种执行模式
    4. 统一错误处理和结果转换
    """

    def __init__(self, tools: list[Tool]):
        """
        初始化工具执行器。

        Args:
            tools: 可用工具列表
        """
        self._tools = tools
        self._tool_map: dict[str, Tool] | None = None

    async def close_tools(self):
        """
        确保所有工具资源被正确释放。

        并发调用所有工具的close()方法。
        """
        tasks = [tool.close() for tool in self._tools if hasattr(tool, "close")]
        res = await asyncio.gather(*tasks)
        return res

    def _normalize_name(self, name: str) -> str:
        """
        标准化工具名称。

        转换规则:
        - 转为小写
        - 移除下划线

        例如: "str_replace_based_edit_tool" -> "strreplacebasededittool"
        """
        return name.lower().replace("_", "")

    @property
    def tools(self) -> dict[str, Tool]:
        """获取工具映射表,以标准化名称为键。"""
        if self._tool_map is None:
            self._tool_map = {self._normalize_name(tool.name): tool for tool in self._tools}
        return self._tool_map

    async def execute_tool_call(self, tool_call: ToolCall) -> ToolResult:
        """
        执行单个工具调用。

        Args:
            tool_call: 待执行的工具调用

        Returns:
            ToolResult: 统一格式的执行结果
        """
        normalized_name = self._normalize_name(tool_call.name)
        if normalized_name not in self.tools:
            # 工具未找到的错误处理
            return ToolResult(
                name=tool_call.name,
                success=False,
                error=f"Tool '{tool_call.name}' not found. Available tools: {[tool.name for tool in self._tools]}",
                call_id=tool_call.call_id,
                id=tool_call.id,
            )

        tool = self.tools[normalized_name]

        try:
            # 调用工具的execute方法
            tool_exec_result = await tool.execute(tool_call.arguments)
            return ToolResult(
                name=tool_call.name,
                success=tool_exec_result.error_code == 0,
                result=tool_exec_result.output,
                error=tool_exec_result.error,
                call_id=tool_call.call_id,
                id=tool_call.id,
            )
        except Exception as e:
            # 捕获意外异常并转换为ToolResult
            return ToolResult(
                name=tool_call.name,
                success=False,
                error=f"Error executing tool '{tool_call.name}': {str(e)}",
                call_id=tool_call.call_id,
                id=tool_call.id,
            )

    async def parallel_tool_call(self, tool_calls: list[ToolCall]) -> list[ToolResult]:
        """
        并行执行多个工具调用。

        使用asyncio.gather实现并发执行,
        适用于独立工具调用的场景。

        Args:
            tool_calls: 待执行的工具调用列表

        Returns:
            工具执行结果列表
        """
        return await asyncio.gather(*[self.execute_tool_call(call) for call in tool_calls])

    async def sequential_tool_call(self, tool_calls: list[ToolCall]) -> list[ToolResult]:
        """
        串行执行多个工具调用。

        按顺序逐个执行,适用于有依赖关系的工具调用。

        Args:
            tool_calls: 待执行的工具调用列表

        Returns:
            工具执行结果列表
        """
        return [await self.execute_tool_call(call) for call in tool_calls]
