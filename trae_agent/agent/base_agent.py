# Copyright (c) 2025 ByteDance Ltd. and/or its affiliates
# SPDX-License-Identifier: MIT

"""
Base Agent 类的LLM代理基类。

本模块定义了BaseAgent抽象类,作为Trae Agent框架中所有基于LLM的代理的基础。
它提供了核心的代理执行循环、工具调用机制和状态管理。

架构概述:
    BaseAgent通过以下阶段管理代理任务的完整生命周期:
    1. 初始化: 设置LLM客户端、工具和配置
    2. 任务创建: 为新任务初始化消息和上下文
    3. 执行循环: 重复调用LLM并执行工具,直到完成
    4. 清理: 释放资源并清理工具状态

代理采用模块化设计,支持:
    - 多种LLM提供商 (OpenAI, Anthropic, Google等)
    - 多种工具类型 (bash、文件编辑、JSON编辑等)
    - 基于Docker的执行模式,用于沙箱环境
    - 用于调试和分析的轨迹记录
    - 用于用户交互的CLI控制台集成
"""

import contextlib
import os
from abc import ABC, abstractmethod
from typing import Union

from trae_agent.agent.agent_basics import AgentExecution, AgentState, AgentStep, AgentStepState
from trae_agent.agent.docker_manager import DockerManager
from trae_agent.tools import tools_registry
from trae_agent.tools.base import Tool, ToolCall, ToolExecutor, ToolResult
from trae_agent.tools.ckg.ckg_database import clear_older_ckg
from trae_agent.tools.docker_tool_executor import DockerToolExecutor
from trae_agent.utils.cli import CLIConsole
from trae_agent.utils.config import AgentConfig, ModelConfig
from trae_agent.utils.llm_clients.llm_basics import LLMMessage, LLMResponse
from trae_agent.utils.llm_clients.llm_client import LLMClient
from trae_agent.utils.trajectory_recorder import TrajectoryRecorder


class BaseAgent(ABC):
    """
    基于LLM的代理抽象基类。

    该类实现了核心的代理循环,交替执行以下步骤:
    1. 调用LLM决定下一步行动
    2. 根据LLM响应执行工具
    3. 将工具结果反馈给LLM

    子类必须实现:
    - new_task(): 使用上下文初始化新任务
    - cleanup_mcp_clients(): 清理任何MCP客户端资源

    代理支持本地和基于Docker的执行模式,用于沙箱化工具执行。
    """

    _tool_caller: Union[ToolExecutor, DockerToolExecutor]

    def __init__(
        self, agent_config: AgentConfig, docker_config: dict | None = None, docker_keep: bool = True
    ):
        """
        Initialize the agent with configuration and optional Docker support.

        Args:
            agent_config: Configuration object containing:
                - model: ModelConfig with LLM provider details
                - tools: List of tool names to enable
                - max_steps: Maximum iterations before stopping
            docker_config: Optional Docker execution configuration:
                - image: Docker image name for new container
                - container_id: Existing container to attach to
                - dockerfile_path: Path to Dockerfile for building
                - docker_image_file: Path to Docker image tar file
                - workspace_dir: Host directory to mount as /workspace
            docker_keep: Whether to keep container after execution (default True)
        """
        # Initialize LLM client based on model provider configuration
        self._llm_client = LLMClient(agent_config.model)
        self._model_config = agent_config.model
        self._max_steps = agent_config.max_steps
        self._initial_messages: list[LLMMessage] = []
        self._task: str = ""

        # Instantiate tools from the registry based on configured tool names
        # Each tool is passed the model provider for provider-specific behavior
        self._tools: list[Tool] = [
            tools_registry[tool_name](model_provider=self._model_config.model_provider.provider)
            for tool_name in agent_config.tools
        ]

        self.docker_keep = docker_keep
        self.docker_manager: DockerManager | None = None

        # Create the tool executor with our tools
        original_tool_executor = ToolExecutor(self._tools)

        # If Docker mode is requested, wrap the executor with Docker support
        # Docker mode provides a sandboxed environment for tool execution
        if docker_config:
            project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            tools_dir = os.path.join(project_root, "dist")

            is_interactive_mode = False
            self.docker_manager = DockerManager(
                image=docker_config.get("image"),
                container_id=docker_config.get("container_id"),
                dockerfile_path=docker_config.get("dockerfile_path"),
                docker_image_file=docker_config.get("docker_image_file"),
                workspace_dir=docker_config["workspace_dir"],
                tools_dir=tools_dir,
                interactive=is_interactive_mode,
            )
            # DockerToolExecutor proxies tool calls to containerized tools
            self._tool_caller = DockerToolExecutor(
                original_executor=original_tool_executor,
                docker_manager=self.docker_manager,
                docker_tools=["bash", "str_replace_based_edit_tool", "json_edit_tool"],
                host_workspace_dir=docker_config.get("workspace_dir"),
                container_workspace_dir=self.docker_manager.container_workspace,
            )
        else:
            # Local execution mode - use tools directly
            self._tool_caller = original_tool_executor

        self._cli_console: CLIConsole | None = None

        # Trajectory recorder for debugging and analysis
        self._trajectory_recorder: TrajectoryRecorder | None = None

        # CKG tool-specific: clear older CKG databases on initialization
        # This prevents stale data from previous runs
        clear_older_ckg()

    @property
    def llm_client(self) -> LLMClient:
        return self._llm_client

    @property
    def trajectory_recorder(self) -> TrajectoryRecorder | None:
        """Get the trajectory recorder for this agent."""
        return self._trajectory_recorder

    def set_trajectory_recorder(self, recorder: TrajectoryRecorder | None) -> None:
        """Set the trajectory recorder for this agent."""
        self._trajectory_recorder = recorder
        # Also set it on the LLM client
        self._llm_client.set_trajectory_recorder(recorder)

    @property
    def cli_console(self) -> CLIConsole | None:
        """Get the CLI console for this agent."""
        return self._cli_console

    def set_cli_console(self, cli_console: CLIConsole | None) -> None:
        """Set the CLI console for this agent."""
        self._cli_console = cli_console

    @property
    def tools(self) -> list[Tool]:
        """Get the tools available to this agent."""
        return self._tools

    @property
    def task(self) -> str:
        """Get the current task of the agent."""
        return self._task

    @task.setter
    def task(self, value: str):
        """Set the current task of the agent."""
        self._task = value

    @property
    def initial_messages(self) -> list[LLMMessage]:
        """Get the initial messages for the agent."""
        return self._initial_messages

    @property
    def model_config(self) -> ModelConfig:
        """Get the model config for the agent."""
        return self._model_config

    @property
    def max_steps(self) -> int:
        """Get the maximum number of steps for the agent."""
        return self._max_steps

    @abstractmethod
    def new_task(
        self,
        task: str,
        extra_args: dict[str, str] | None = None,
        tool_names: list[str] | None = None,
    ):
        """Create a new task."""
        pass

    async def execute_task(self) -> AgentExecution:
        """
        Execute the current task using the agent's core loop.

        This method implements the main agent execution cycle:

        1. Start Docker container if in Docker mode
        2. Loop for up to max_steps iterations:
           a. Call _run_llm_step() to get LLM response and handle tool calls
           b. Finalize the step (record trajectory, update console)
           c. Check if task is complete, break if so
        3. Handle cleanup (close tools, stop Docker, cleanup MCP)
        4. Return execution summary

        Returns:
            AgentExecution: Contains complete execution history including:
                - All steps taken
                - Final result or error message
                - Total tokens used
                - Execution time
                - Success status

        The execution flow diagram:
        ```
        START -> [Docker Start?] -> YES -> Start Container
                  |                        |
                  NO                       v
                  |                  Execute Loop
                  |                        |
                  v                        v
            Execute Loop <------- [Get LLM Response]
                  |                        |
                  |                        v
                  |              [Has Tool Calls?] -> YES -> Execute Tools
                  |                        |                    |
                  |                        NO                   v
                  |                        |              Feed Results to LLM
                  |                        |                    |
                  v                        v                    v
            [Complete?] -> YES -> Finalize and Return
                  |
                  NO
                  |
                  v
            [Max Steps?] -> YES -> Error: Max Steps Exceeded
                  |
                  NO
                  v
            Next Iteration
        ```
        """
        import time

        # Start Docker container if in Docker mode
        if self.docker_manager:
            self.docker_manager.start()

        start_time = time.time()
        execution = AgentExecution(task=self._task, steps=[])
        step: AgentStep | None = None

        try:
            messages = self._initial_messages
            step_number = 1
            execution.agent_state = AgentState.RUNNING

            # Main execution loop - iterate until completion or max_steps
            while step_number <= self._max_steps:
                # Create new step with THINKING state
                step = AgentStep(step_number=step_number, state=AgentStepState.THINKING)
                try:
                    # Run LLM step - this handles tool calls if needed
                    messages = await self._run_llm_step(step, messages, execution)
                    # Finalize step - record trajectory and update CLI console
                    await self._finalize_step(step, messages, execution)
                    # Check if agent completed the task
                    if execution.agent_state == AgentState.COMPLETED:
                        break
                    step_number += 1
                except Exception as error:
                    # Handle errors during step execution
                    execution.agent_state = AgentState.ERROR
                    step.state = AgentStepState.ERROR
                    step.error = str(error)
                    await self._finalize_step(step, messages, execution)
                    break

            # Check if we exited loop due to max_steps without completion
            if step_number > self._max_steps and not execution.success:
                execution.final_result = "Task execution exceeded maximum steps without completion."
                execution.agent_state = AgentState.ERROR

        except Exception as e:
            # Catch-all for unexpected errors
            execution.final_result = f"Agent execution failed: {str(e)}"

        finally:
            # Cleanup: Stop Docker container if configured
            if self.docker_manager and not self.docker_keep:
                self.docker_manager.stop()

        # Ensure tool resources are released
        await self._close_tools()

        execution.execution_time = time.time() - start_time

        # Clean up any MCP clients to prevent resource leaks
        with contextlib.suppress(Exception):
            await self.cleanup_mcp_clients()

        # Final console update
        self._update_cli_console(step, execution)
        return execution

    async def _close_tools(self):
        """Release tool resources, mainly about BashTool object."""
        if self._tool_caller:
            # Ensure all tool resources are properly released.
            res = await self._tool_caller.close_tools()
            return res

    async def _run_llm_step(
        self, step: "AgentStep", messages: list["LLMMessage"], execution: "AgentExecution"
    ) -> list["LLMMessage"]:
        # Display thinking state
        step.state = AgentStepState.THINKING
        self._update_cli_console(step, execution)
        # Get LLM response
        llm_response = self._llm_client.chat(messages, self._model_config, self._tools)
        step.llm_response = llm_response

        # Display step with LLM response
        self._update_cli_console(step, execution)

        # Update token usage
        self._update_llm_usage(llm_response, execution)

        if self.llm_indicates_task_completed(llm_response):
            if self._is_task_completed(llm_response):
                execution.agent_state = AgentState.COMPLETED
                execution.final_result = llm_response.content
                execution.success = True
                return messages
            else:
                execution.agent_state = AgentState.RUNNING
                return [LLMMessage(role="user", content=self.task_incomplete_message())]
        else:
            tool_calls = llm_response.tool_calls
            return await self._tool_call_handler(tool_calls, step)

    async def _finalize_step(
        self, step: "AgentStep", messages: list["LLMMessage"], execution: "AgentExecution"
    ) -> None:
        step.state = AgentStepState.COMPLETED
        self._record_handler(step, messages)
        self._update_cli_console(step, execution)
        execution.steps.append(step)

    def reflect_on_result(self, tool_results: list[ToolResult]) -> str | None:
        """Reflect on tool execution result. Override for custom reflection logic."""
        if len(tool_results) == 0:
            return None

        reflection = "\n".join(
            f"The tool execution failed with error: {tool_result.error}. Consider trying a different approach or fixing the parameters."
            for tool_result in tool_results
            if not tool_result.success
        )

        return reflection

    def llm_indicates_task_completed(self, llm_response: LLMResponse) -> bool:
        """Check if the LLM indicates that the task is completed. Override for custom logic."""
        completion_indicators = [
            "task completed",
            "task finished",
            "done",
            "completed successfully",
            "finished successfully",
        ]

        response_lower = llm_response.content.lower()
        return any(indicator in response_lower for indicator in completion_indicators)

    def _is_task_completed(self, llm_response: LLMResponse) -> bool:  # pyright: ignore[reportUnusedParameter]
        """Check if the task is completed based on the response. Override for custom logic."""
        return True

    def task_incomplete_message(self) -> str:
        """Return a message indicating that the task is incomplete. Override for custom logic."""
        return "The task is incomplete. Please try again."

    @abstractmethod
    async def cleanup_mcp_clients(self) -> None:
        """Clean up MCP clients. Override in subclasses that use MCP."""
        pass

    def _update_cli_console(
        self, step: AgentStep | None = None, agent_execution: AgentExecution | None = None
    ) -> None:
        if self.cli_console:
            self.cli_console.update_status(step, agent_execution)

    def _update_llm_usage(self, llm_response: LLMResponse, execution: AgentExecution):
        if not llm_response.usage:
            return
        # if execution.total_tokens is None then set it to be llm_response.usage else sum it up
        # execution.total_tokens is not None
        if not execution.total_tokens:
            execution.total_tokens = llm_response.usage
        else:
            execution.total_tokens += llm_response.usage

    def _record_handler(self, step: AgentStep, messages: list[LLMMessage]) -> None:
        if self.trajectory_recorder:
            self.trajectory_recorder.record_agent_step(
                step_number=step.step_number,
                state=step.state.value,
                llm_messages=messages,
                llm_response=step.llm_response,
                tool_calls=step.tool_calls,
                tool_results=step.tool_results,
                reflection=step.reflection,
                error=step.error,
            )

    async def _tool_call_handler(
        self, tool_calls: list[ToolCall] | None, step: AgentStep
    ) -> list[LLMMessage]:
        messages: list[LLMMessage] = []
        if not tool_calls or len(tool_calls) <= 0:
            messages = [
                LLMMessage(
                    role="user",
                    content="It seems that you have not completed the task.",
                )
            ]
            return messages

        step.state = AgentStepState.CALLING_TOOL
        step.tool_calls = tool_calls
        self._update_cli_console(step)

        if self._model_config.parallel_tool_calls:
            tool_results = await self._tool_caller.parallel_tool_call(tool_calls)
        else:
            tool_results = await self._tool_caller.sequential_tool_call(tool_calls)
        step.tool_results = tool_results
        self._update_cli_console(step)
        for tool_result in tool_results:
            # Add tool result to conversation
            message = LLMMessage(role="user", tool_result=tool_result)
            messages.append(message)

        reflection = self.reflect_on_result(tool_results)
        if reflection:
            step.state = AgentStepState.REFLECTING
            step.reflection = reflection

            # Display reflection
            self._update_cli_console(step)

            messages.append(LLMMessage(role="assistant", content=reflection))

        return messages
