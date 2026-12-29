export type Review = {
  path: string;
  scope: string;
  create?: boolean;
  diff?: string;
  bytes?: number;
  command?: string;
  timeout?: number;
};

export function ReviewBody({ item }: { item: Review }) {
  if (item.command != null)
    return (
      <section className="review-body">
        <small>
          工作目录 {item.path}（项目根目录） · 超时 {item.timeout} 秒
        </small>
        <pre tabIndex={0} aria-label="完整 Bash 命令">
          {item.command}
        </pre>
      </section>
    );
  if (item.diff == null) return null;
  return (
    <section className="review-body">
      <small>
        {item.create ? "新建文件" : "修改文件"} · {item.path} · {item.bytes}{" "}
        字节
      </small>
      <pre className="diff" tabIndex={0} aria-label="完整文件差异">
        {item.diff
          ? item.diff.split("\n").map((line, i) => (
              <span
                key={i}
                className={
                  i < 2
                    ? "meta"
                    : line.startsWith("+")
                      ? "addition"
                      : line.startsWith("-")
                        ? "deletion"
                        : ""
                }
              >
                {line.replaceAll("\r", "␍")}
                {"\n"}
              </span>
            ))
          : item.create
            ? "新建空文件"
            : "内容无变化"}
      </pre>
    </section>
  );
}

export type Trace = {
  run_id: string;
  seq: number;
  type: string;
  data: Partial<Review> & {
    token?: string;
    path?: string;
    summary?: string;
    arguments?: string;
    arguments_truncated?: boolean;
    result?: string;
    truncated?: boolean;
    tool_name?: string;
    tool_use_id?: string;
    elapsed_ms?: number;
    exit_code?: number;
    node_check?: {
      step: "test" | "build";
      status: "passed" | "failed" | "unverified";
    };
    changed?: string[];
    notice?: string;
    decision?: string;
    review?: Review;
    task?: { id: number; subject: string; status: string };
    error_class?: string;
  };
};

type Call = {
  start: Trace;
  end?: Trace;
  authorized?: boolean;
  requested?: boolean;
  decision?: string;
  review?: Review;
  text: string;
};
const labels: Record<string, string> = {
  task_create: "创建任务",
  task_get: "查看任务",
  task_list: "查看任务清单",
  task_update: "更新任务",
  list_dir: "列出目录",
  read_file: "读取文件",
  check_project: "检查项目配置",
  write_file: "写入文件",
  bash: "执行 Bash",
};
const rules: Record<string, string> = {
  allow_once: "仅允许本次",
  deny_once: "仅拒绝本次",
  always_allow: "本会话始终允许",
  always_deny: "本会话始终拒绝",
  session_allow: "沿用会话允许",
  session_deny: "沿用会话拒绝",
  timeout: "审批超时",
  invalid_target: "目标不可安全写入",
  sensitive_review: "提案包含敏感内容，已阻止",
};
const failures: Record<string, string> = {
  permission_denied: "已拒绝",
  timeout: "工具执行超时",
  invalid_path: "路径类型不符",
  not_found: "路径不存在或不可访问",
  invalid_config: "项目配置无法核验",
  schema_error: "工具参数无效",
  rate_limited: "工具调用受限",
  write_failed: "写入失败，请检查文件权限和可用空间",
  stale_file: "文件已变化，需要重新审批",
  unavailable: "隔离执行服务不可用，命令未执行",
  unknown_result: "结果待核对，请先检查工作区，未自动重试",
  snapshot_failed: "项目超限或包含不支持的文件，未执行",
  sync_failed: "未能同步工作区",
  command_timeout: "命令超时",
  command_failed: "命令失败",
  workspace_quota: "当前工作区容量不足",
  site_quota: "全站存储空间不足",
  source_denied: "仅允许单独安装受控目录中的指定包和版本",
  source_failed: "软件源不可用或制品校验失败，未安装",
  install_failed: "依赖安装失败",
};

// 一轮内按调用编号配对。保留工具前的文本，末段由持久化回答校准。
export function timeline(events: Trace[]) {
  const calls = new Map<string, Call>();
  const tasks = new Map<number, NonNullable<Trace["data"]["task"]>>();
  let text = "";
  for (const event of events) {
    const { data, type } = event;
    if (type === "llm.token") text += data.token || "";
    if (data.task) tasks.set(data.task.id, data.task);
    const id = data.tool_use_id;
    if (!id) continue;
    if (type === "tool.call_started" && !calls.has(id)) {
      calls.set(id, { start: event, text });
      text = "";
    }
    const call = calls.get(id);
    if (!call) continue;
    if (type === "permission.requested") {
      call.requested = true;
      call.review = {
        ...data,
        path: data.path || ".",
        scope: data.scope || "",
      };
    }
    if (type === "permission.granted") call.authorized = true;
    if (data.decision) call.decision = data.decision;
    if (data.review) call.review = data.review;
    if (type === "tool.call_finished" || type === "tool.call_failed")
      call.end = event;
  }
  return { calls: [...calls.values()], tasks: [...tasks.values()], text };
}

function info(call: Call, busy: boolean) {
  const { start, end, decision } = call;
  const name = start.data.tool_name || "unknown";
  const uncertain =
    !end &&
    !busy &&
    call.authorized &&
    (name === "bash" || name === "write_file");
  const failed = end?.type === "tool.call_failed";
  const status = failed
    ? decision === "timeout"
      ? "审批超时"
      : decision === "invalid_target"
        ? "目标不可安全写入"
        : failures[end.data.error_class || ""] || "执行失败"
    : end
      ? "完成"
      : busy
        ? "进行中"
        : uncertain
          ? "结果待核对"
          : call.requested && !decision
            ? "审批已失效"
            : "已中断";
  return {
    id: "call-" + start.run_id + "-" + start.seq,
    name,
    label: labels[name] || "未知工具",
    failed,
    status,
    summary: [start.data.path, end?.data.summary].filter(Boolean).join(" · "),
    state: failed || uncertain ? "fail" : end ? "ok" : "",
  };
}

export function NodeChecks({ events }: { events: Trace[] }) {
  const checks = { test: "unverified", build: "unverified" };
  for (const { data } of events) {
    if (data.node_check) checks[data.node_check.step] = data.node_check.status;
  }
  const labels: Record<string, string> = {
    passed: "通过",
    failed: "失败",
    unverified: "未验证",
  };
  return (
    <div className="node-checks" aria-label="本轮验证结果">
      <span data-state={checks.test}>单元测试 · {labels[checks.test]}</span>
      <span data-state={checks.build}>静态构建 · {labels[checks.build]}</span>
    </div>
  );
}

export function ToolCards({
  events,
  busy,
}: {
  events: Trace[];
  busy: boolean;
}) {
  return timeline(events).calls.map((call) => {
    const { name, label, failed, status, summary, state, id } = info(
      call,
      busy,
    );
    const { start, end, decision } = call;
    return (
      <div key={id}>
        {call.text && <p className="answer">{call.text}</p>}
        <details
          id={id}
          className={"tool-card " + state}
          open={end?.data.exit_code != null || undefined}
        >
          <summary>
            <span>
              {label} {summary && <code>{summary}</code>}
            </span>
            <small>
              {status}
              {end && " · " + end.data.elapsed_ms + " ms"}
            </small>
          </summary>
          <div className="tool-body">
            {name !== "bash" && (
              <>
                <small>
                  {name} · 参数{start.data.arguments_truncated && "（已截断）"}
                </small>
                <pre>{start.data.arguments ?? "旧记录未保存参数"}</pre>
              </>
            )}
            {decision && <p>{rules[decision] || "已处理"}</p>}
            {call.review && (!busy || decision) && (
              <ReviewBody item={call.review} />
            )}
            {end?.data.notice && <p>{end.data.notice}</p>}
            {!!end?.data.changed?.length &&
              (end.data.changed.length > 5 ? (
                <details>
                  <summary>文件变更 · {end.data.changed.length} 项</summary>
                  <pre>{end.data.changed.join("\n")}</pre>
                </details>
              ) : (
                <p>文件变更 · {end.data.changed.join("、")}</p>
              ))}
            {end && (!failed || end.data.exit_code != null) && (
              <>
                <small>工具输出{end.data.truncated && "（已截断）"}</small>
                <pre>
                  {end.data.result === ""
                    ? "（空）"
                    : (end.data.result ?? "旧记录未保存输出")}
                </pre>
              </>
            )}
          </div>
        </details>
      </div>
    );
  });
}

export function Activity({
  events,
  busy,
  jump,
}: {
  events: Trace[];
  busy: boolean;
  jump: (id: string) => void;
}) {
  const { calls, tasks } = timeline(events);
  return (
    <>
      <h3>
        任务清单{" "}
        <small>
          {tasks.filter((t) => t.status === "completed").length} /{" "}
          {tasks.length}
        </small>
      </h3>
      {!tasks.length && <p className="hint">暂无任务</p>}
      {tasks.map((task) => (
        <div className="task" key={task.id}>
          <b className={task.status}>{task.status === "completed" && "✓"}</b>
          {task.subject}
        </div>
      ))}
      <div className="rule" />
      <h3>
        执行时间线 <small>{calls.length} 次调用</small>
      </h3>
      {!calls.length && <p className="hint">暂无工具调用</p>}
      <div className="steps">
        {calls.map((call) => {
          const { id, state, label, name, status, summary } = info(call, busy);
          return (
            <button
              key={id}
              className={"step " + state}
              onClick={() => jump(id)}
            >
              <b />
              <div>
                {label}
                <span>{summary || name}</span>
              </div>
              <small>{status}</small>
            </button>
          );
        })}
      </div>
      <div className="rule" />
    </>
  );
}

export function terminal(events: Trace[]) {
  return ["run.committed", "run.failed", "run.interrupted"].includes(
    events.at(-1)?.type ?? "",
  );
}

// 历史与实时订阅共用连续游标，断档时只保留已确认的前缀。
export function subscribe<T extends { events: Trace[]; done: boolean }>(
  rid: string,
  prior: Trace[],
  receive: (events: Trace[], batch: T) => void,
  link: (status: string) => void,
  finished: () => Promise<void>,
) {
  let events = prior;
  let cursor = prior.at(-1)?.seq ?? 0;
  let disposed = false;
  let timer = 0;
  let socket: WebSocket;
  function reconnect() {
    if (disposed || timer) return;
    link("正在重连");
    timer = window.setTimeout(open, 1000);
  }
  function open() {
    if (disposed) return;
    timer = 0;
    const scheme = location.protocol === "https:" ? "wss://" : "ws://";
    socket = new WebSocket(
      scheme + location.host + "/ws/runs/" + rid + "?after=" + cursor,
    );
    let closed = false;
    socket.onopen = () => {
      if (!disposed) link("已连接");
    };
    socket.onmessage = (message) => {
      if (disposed || closed) return;
      const batch: T = JSON.parse(message.data);
      const fresh: Trace[] = [];
      let gap = false;
      for (const e of batch.events) {
        if (e.run_id !== rid || e.seq <= cursor) continue;
        if (e.seq !== cursor + 1) {
          gap = true;
          break;
        }
        fresh.push(e);
        cursor = e.seq;
      }
      events = events.concat(fresh);
      if (gap || (batch.done && !terminal(events))) {
        closed = true;
        socket.close();
        reconnect();
        return;
      }
      receive(events, batch);
      if (batch.done && terminal(events)) {
        closed = true;
        void finished().catch(reconnect);
      }
    };
    socket.onclose = (event) => {
      if (disposed || closed) return;
      closed = true;
      if (event.code === 1008) link("凭证失效");
      else reconnect();
    };
  }
  open();
  return () => {
    disposed = true;
    clearTimeout(timer);
    socket.close();
  };
}
