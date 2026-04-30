export type SSEEventType =
  | "thinking"
  | "content"
  | "tool_call"
  | "tool_result"
  | "subagent_status"
  | "subagent_result"
  | "memory_update"
  | "user_memory"
  | "todo_update"
  | "mode_selected"
  | "loop_warning"
  | "context_compacted"
  | "review_complete"
  | "skill_pending"
  | "done"
  | "error";

export interface ReviewNotice {
  id: string;
  memoriesAdded: number;
  skillsProposed: number;
  passesRun?: string[];
  receivedAt: number;
}

export interface PendingSkill {
  name: string;
  description: string;
  triggers: string[];
  execution_mode?: string;
  path?: string;
}

export interface AgentStep {
  id: string;
  type: "thinking" | "tool_call" | "tool_result" | "subagent_status" | "subagent_done";
  content: string;
  status?: "running" | "completed" | "failed";
  timestamp: number;
}

export interface Message {
  id: string;
  role: "user" | "assistant" | "processing";
  content: string;
  thinking?: string;
  toolCalls?: ToolCallInfo[];
  timestamp: number;
  /** Elapsed ms between user send and first assistant token (assistant only). */
  firstTokenMs?: number;
  /** Elapsed ms between user send and stream done (assistant only). */
  durationMs?: number;
}

export interface ToolCallInfo {
  name: string;
  query: string;
  preview?: string;
}

export interface SubagentTask {
  taskId: string;
  status: "pending" | "running" | "completed" | "failed" | "timed_out";
  type: string;
  label?: string;
  output?: string;
}

export interface MemoryFact {
  id: string;
  content: string;
  category: string;
  confidence: number;
}

export interface Thread {
  thread_id: string;
  title?: string;
  updated_at?: string;
}

export type ExecutionMode = "flash" | "thinking" | "pro" | "ultra";

export interface TodoItem {
  id: string;
  content: string;
  status: "pending" | "in_progress" | "completed" | "failed";
  error?: string;
}
