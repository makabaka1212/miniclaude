import { useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import "./style.css";

type Session = { sid: string; title: string; status: string };
type Usage = {
  calls: number;
  pending: number;
  input_tokens: number;
  cache_read_input_tokens: number;
  output_tokens: number;
};
type Run = {
  rid: string;
  question: string;
  answer: string;
  status: string;
  usage?: Usage;
};
type Pending = { aid: string; path: string; expires: number };
type Trace = {
  run_id: string;
  seq: number;
  type: string;
  data: {
    token?: string;
    path?: string;
    summary?: string;
    tool_name?: string;
    tool_use_id?: string;
    elapsed_ms?: number;
    decision?: string;
    task?: { id: number; subject: string; status: string };
    error_class?: string;
  };
};
type Batch = { events: Trace[]; done: boolean; pending: Pending | null; usage: Usage };
type Request = { client_msg_id: string; content: string };
const promptText =
  "请创建一个“分析启动方式”任务，分别读取 README.md 和 pyproject.toml，完成后更新任务状态。用四行说明 Python 最低版本、启动命令、测试命令和一条测试建议。";
const followText = "把刚才的启动步骤压缩为三行";
const paths = {
  plus: "M12 5v14M5 12h14",
  chat: "M4 5h16v12H9l-5 4z",
  folder: "M3 6h7l2 2h9v11H3z",
  file: "M6 3h8l4 4v14H6zM14 3v5h4M9 12h6M9 16h4",
  up: "M12 19V5m-6 6 6-6 6 6",
  arrow: "M5 12h14m-6-6 6 6-6 6",
  check: "m5 12 4 4L19 6",
  close: "m6 6 12 12M6 18 18 6",
  panels: "M3 4h18v16H3zM9 4v16",
  pulse: "M2 12h5l3-8 4 16 3-8h5",
  lock: "M5 10h14v11H5zM8 10V7a4 4 0 0 1 8 0v3M12 14v3",
  list: "M4 6h1m4 0h11M4 12h1m4 0h11M4 18h1m4 0h11",
  terminal: "m5 6 6 6-6 6m8 0h6",
};
function Icon({ i }: { i: keyof typeof paths }) {
  return (
    <svg
      aria-hidden="true"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.7"
      strokeLinecap="round"
      strokeLinejoin="round"
    >
      <path d={paths[i]} />
    </svg>
  );
}
function Mark() {
  return (
    <svg className="mark" viewBox="0 0 40 40" fill="none" aria-hidden="true">
      {Array.from({ length: 10 }, (_, i) => (
        <path
          key={i}
          transform={`rotate(${36 * i} 20 20)`}
          d="M20 4v9"
          stroke="currentColor"
          strokeWidth="4.6"
          strokeLinecap="round"
        />
      ))}
    </svg>
  );
}

const errors: Record<string, string> = {
  LOGIN_REQUIRED: "访客凭证已过期，请刷新页面。",
  SESSION_BUSY: "已有一轮任务在运行。",
  GLOBAL_BUSY: "服务器繁忙，输入已保留。请稍后手动重试。",
  REQUEST_CONFLICT: "这条消息已提交过，修改内容后请重新发送。",
  APPROVAL_EXPIRED: "审批已处理或过期。",
};
async function api(url: string, body?: object) {
  const response = await fetch(
    "/api" + url,
    body
      ? {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-Mini-Request": "web",
          },
          body: JSON.stringify(body),
        }
      : {},
  );
  const result = await response.json();
  if (!response.ok)
    throw new Error(errors[result.detail] ?? "请求未完成，请稍后重试。");
  return result;
}

function UsageDetails({ usage, busy }: { usage?: Usage; busy: boolean }) {
  if (!usage?.calls) return null;
  return (
    <details className="usage">
      <summary>本轮模型调用 {usage.calls} 次 · 查看用量</summary>
      {usage.calls > usage.pending && (
        <div>
          输入 {usage.input_tokens.toLocaleString()} Token
          （含缓存命中 {usage.cache_read_input_tokens.toLocaleString()}） ·
          输出 {usage.output_tokens.toLocaleString()} Token
        </div>
      )}
      {usage.pending > 0 && (
        <div>{usage.pending} 次{busy ? "尚未收到回执" : "用量待核对"}，未计入合计</div>
      )}
    </details>
  );
}

function Activity({
  events,
  busy,
  finished,
}: {
  events: Trace[];
  busy: boolean;
  finished: boolean;
}) {
  const tasks = Array.from(
    new Map(
      events.flatMap(({ data }) =>
        data.task ? [[data.task.id, data.task] as const] : [],
      ),
    ).values(),
  );
  const calls = events.filter((e) => e.type === "tool.call_started");
  const names: Record<string, string> = {
    task_create: "创建任务",
    task_get: "查看任务",
    task_list: "查看任务清单",
    list_dir: "列出示例目录",
    task_update: "更新任务状态",
    read_file: "读取文件",
  };
  return (
    <>
      <h3>
        <Icon i="list" />
        任务清单{" "}
        <small>
          {tasks.length
            ? `${tasks.filter((t) => t.status === "completed").length} / ${tasks.length}`
            : "0"}
        </small>
      </h3>
      {tasks.length ? (
        tasks.map((task) => (
          <div className="task" key={task.id}>
            <b className={task.status}>
              {task.status === "completed" && <Icon i="check" />}
            </b>
            {task.subject}
          </div>
        ))
      ) : (
        <p className="hint">
          {finished ? "本轮没有创建任务。" : "发送问题后，任务会显示在这里。"}
        </p>
      )}
      <div className="rule" />
      <h3>
        <Icon i="pulse" />
        执行时间线 <small>{calls.length} 次调用</small>
      </h3>
      {!calls.length && (
        <p className="hint">{finished ? "本轮没有调用工具" : "等待工具调用"}</p>
      )}
      <div className="steps">
        {calls.map((e) => {
          const end = [...events]
            .reverse()
            .find(
              (f) =>
                f.data.tool_use_id === e.data.tool_use_id &&
                ["tool.call_finished", "tool.call_failed"].includes(f.type),
            );
          const failed = end?.type === "tool.call_failed";
          const summary = end?.data.summary || e.data.path;
          return (
            <div
              key={e.seq}
              className={"step " + (failed ? "fail" : end ? "ok" : "")}
            >
              <b />
              <div>
                {names[e.data.tool_name!] ?? e.data.tool_name}
                <span>
                  {e.data.tool_name}
                  {summary && " · " + summary}
                </span>
              </div>
              <small>
                {failed
                  ? end?.data.error_class === "permission_denied"
                    ? "已拒绝"
                    : "失败"
                  : end
                    ? "完成 · " + end.data.elapsed_ms + " ms"
                    : busy
                      ? "进行中"
                      : "已停止"}
              </small>
            </div>
          );
        })}
      </div>
      <div className="rule" />
      <h3>
        <Icon i="folder" />
        示例文件
      </h3>
      {["README.md", "pyproject.toml"].map((f, i) => (
        <div key={f} className="source">
          <Icon i="file" />
          {f}
          {i === 1 && <Icon i="lock" />}
        </div>
      ))}
    </>
  );
}

function App() {
  const [model, setModel] = useState<{ mode: string; model: string } | null>(
    null,
  );
  const [sessions, setSessions] = useState<Session[]>([]);
  const [sid, setSid] = useState("");
  const [runs, setRuns] = useState<Run[]>([]);
  const [liveUsage, setLiveUsage] = useState<{ rid: string; usage: Usage }>();
  const [events, setEvents] = useState<Trace[]>([]);
  const [pending, setPending] = useState<Pending | null>(null);
  const [draft, setDraft] = useState(promptText);
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);
  const [approvalBusy, setApprovalBusy] = useState(false);
  const [link, setLink] = useState("连接中");
  const [drawer, setDrawer] = useState("");
  const [now, setNow] = useState(Date.now());
  const log = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);
  const selection = useRef("");
  const drafts = useRef(new Map<string, string>());
  const retries = useRef(new Map<string, Request>());
  const last = runs.at(-1);
  const busy = last?.status === "running";
  const text = events
    .slice(events.map((e) => e.type).lastIndexOf("step.started") + 1)
    .map((e) => e.data.token || "")
    .join("");
  const denied = events.some((e) => e.type === "permission.denied");
  const notice = (e: unknown) =>
    setError(e instanceof Error ? e.message : "连接失败，请刷新后重试。");

  function edit(value: string) {
    drafts.current.set(sid, value);
    setDraft(value);
  }
  async function select(id: string) {
    selection.current = id;
    setDrawer("");
    setError("");
    setSid("");
    setRuns([]);
    setEvents([]);
    setPending(null);
    setDraft("");
    const h = await api("/sessions/" + id);
    if (selection.current !== id) return;
    localStorage.setItem("mini.sid", id);
    setRuns(h.runs);
    setDraft(drafts.current.get(id) ?? (h.runs.length ? "" : promptText));
    setSid(id);
    setLink("已连接");
  }
  async function init(fresh = false, newChat = false) {
    try {
      setModel(await api("/model"));
      await api(fresh ? "/guest?fresh=true" : "/guest", {});
      if (fresh) {
        drafts.current.clear();
        retries.current.clear();
        selection.current = "";
        setSid("");
        setSessions([]);
        setDraft("");
        setPending(null);
        setRuns([]);
        setEvents([]);
        localStorage.removeItem("mini.sid");
      }
      const data = await api("/sessions");
      let list: Session[] = data.sessions;
      if (!list.length || newChat) {
        const id = (await api("/sessions", {})).session_id;
        list = [{ sid: id, title: "", status: "" }, ...list];
      }
      setSessions(list);
      const active = list.find(
        (s) => s.sid === localStorage.getItem("mini.sid"),
      );
      await select(!newChat && active ? active.sid : list[0].sid);
    } catch (e) {
      setLink("连接失败");
      notice(e);
    }
  }
  useEffect(() => {
    void init();
  }, []);
  useEffect(() => {
    const div = log.current;
    if (div) div.scrollTop = div.scrollHeight;
  }, [runs, text, pending?.aid]);
  useEffect(() => {
    if (!pending) return;
    setNow(Date.now());
    const timer = setInterval(() => setNow(Date.now()), 500);
    return () => clearInterval(timer);
  }, [pending?.aid]);

  useEffect(() => {
    if (!last || !sid) return;
    let stopped = false,
      cursor = 0,
      timer = 0,
      socket: WebSocket;
    let disposed = false;
    const rid = last.rid;
    setEvents([]);
    setPending(null);
    function open() {
      if (stopped) return;
      timer = 0;
      socket = new WebSocket(
        `${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws/runs/${rid}?after=${cursor}`,
      );
      socket.onopen = () => {
        if (!stopped) setLink("已连接");
      };
      socket.onmessage = async (message) => {
        if (stopped || selection.current !== sid) return;
        const batch: Batch = JSON.parse(message.data);
        setLiveUsage({ rid, usage: batch.usage });
        const fresh: Trace[] = [];
        let gap = false;
        for (const e of batch.events) {
          if (e.run_id !== rid || e.seq <= cursor) continue;
          if (e.seq !== cursor + 1) {
            gap = true;
            socket.close();
            break;
          }
          fresh.push(e);
          cursor = e.seq;
        }
        setEvents((old) => [...old, ...fresh]);
        if (gap) return;
        setPending(batch.pending);
        if (batch.done) {
          stopped = true;
          setPending(null);
          try {
            const [h, s] = await Promise.all([
              api("/sessions/" + sid),
              api("/sessions"),
            ]);
            if (!disposed && selection.current === sid) {
              setRuns(h.runs);
              setSessions(s.sessions);
            }
          } catch (e) {
            if (!disposed) {
              setLink("正在重连");
              stopped = false;
              timer = window.setTimeout(open, 1000);
            }
          }
        }
      };
      socket.onclose = (e) => {
        if (stopped || timer) return;
        if (e.code === 1008) {
          setLink("凭证失效");
          setError("无法访问该运行，请刷新页面。");
          return;
        }
        setLink("正在重连");
        timer = window.setTimeout(open, 1000);
      };
    }
    open();
    return () => {
      disposed = true;
      stopped = true;
      clearTimeout(timer);
      socket.close();
    };
  }, [sid, last?.rid]);

  async function send() {
    const content = draft.trim();
    if (!sid || busy || saving || !content) return;
    setError("");
    setSaving(true);
    const retry = retries.current.get(sid);
    const payload =
      retry?.content === content
        ? retry
        : { client_msg_id: crypto.randomUUID(), content };
    retries.current.set(sid, payload);
    try {
      const { run_id } = await api(`/sessions/${sid}/messages`, payload);
      drafts.current.delete(sid);
      retries.current.delete(sid);
      if (selection.current !== sid) return;
      setDraft("");
      setEvents([]);
      setRuns((old) => [
        ...old.filter((r) => r.rid !== run_id),
        { rid: run_id, question: content, status: "running", answer: "" },
      ]);
      setSessions((old) =>
        old.map((s) =>
          s.sid === sid
            ? { ...s, title: s.title || content, status: "running" }
            : s,
        ),
      );
    } catch (e) {
      notice(e);
    } finally {
      setSaving(false);
    }
  }

  async function decide(choice: string) {
    if (!pending || !last || approvalBusy) return;
    setApprovalBusy(true);
    setError("");
    try {
      await api(`/runs/${last.rid}/approvals/${pending.aid}`, {
        decision: choice,
      });
      setPending((current) => current?.aid === pending.aid ? null : current);
    } catch (e) {
      if (selection.current === sid) notice(e);
    } finally {
      setApprovalBusy(false);
    }
  }
  const remaining = Math.max(
    0,
    Math.ceil((pending?.expires || 0) - now / 1000),
  );
  return (
    <div className={"workspace " + drawer}>
      {drawer && (
        <button
          className="shade"
          aria-label="收起侧栏"
          onClick={() => setDrawer("")}
        />
      )}
      <aside className="rail">
        <div className="brand">
          <Mark />
          MiniClaude
        </div>
        <button
          className="new"
          disabled={saving}
          onClick={() => void init(false, true)}
        >
          <Icon i="plus" />
          新建会话
        </button>
        <div className="caption">最近会话</div>
        <nav>
          {sessions.map((s) => (
            <button
              key={s.sid}
              disabled={saving}
              className={s.sid === sid ? "chosen" : ""}
              onClick={() => select(s.sid).catch(notice)}
            >
              <Icon i="chat" />
              <span>{s.title || "新会话"}</span>
              {s.status === "running" && <i />}
            </button>
          ))}
        </nav>
        <div className="visitor">
          <b>访</b>
          <div>
            匿名访客
            <small>
              {model?.mode === "live"
                ? "在线模型 · 只读工具"
                : "离线模拟 · 只读工具"}
            </small>
          </div>
          <button
            disabled={busy || saving}
            onClick={() => {
              if (confirm("切换后将无法找回本访客的会话。继续吗？"))
                void init(true);
            }}
          >
            切换
          </button>
        </div>
      </aside>
      <main>
        <header>
          <button
            className="menu"
            aria-label="会话列表"
            onClick={() => setDrawer("left")}
          >
            <Icon i="panels" />
          </button>
          <Icon i="folder" />
          Ember Notes <span className="flag">只读示例</span>
          <span className="connection">
            <i />
            {link}
          </span>
          <button className="info" onClick={() => setDrawer("right")}>
            <Icon i="pulse" />
            执行详情
          </button>
        </header>
        <div className="log" ref={log}>
          <section>
            {!runs.length && (
              <div className="intro">
                <Mark />
                <h1>用 MiniClaude 读懂项目</h1>
                <p>
                  从 Ember Notes 的启动方式开始。在执行详情中查看任务，读取
                  pyproject.toml 前由你确认。
                </p>
                <button
                  className="example"
                  onClick={() => {
                    edit(promptText);
                    input.current?.focus();
                  }}
                >
                  <Icon i="terminal" />
                  <div>
                    分析启动方式
                    <small>读取两个文件，给出启动命令和测试建议</small>
                  </div>
                  <Icon i="arrow" />
                </button>
              </div>
            )}
            {runs.map((r) => (
              <article key={r.rid}>
                <div className="question">{r.question}</div>
                <h4>
                  <Mark />
                  MiniClaude{" "}
                  <small>
                    {r.status === "committed"
                      ? "已保存"
                      : r.status === "running"
                        ? "执行中"
                        : ""}
                  </small>
                </h4>
                {r.status === "running" ? (
                  <>
                    {pending ? (
                      <div className="approval">
                        <strong>
                          <Icon i="lock" />
                          允许读取 {pending.path} 吗？
                        </strong>
                        <p>仅限当前示例项目。{remaining} 秒后自动拒绝。</p>
                        <div>
                          <button
                            disabled={approvalBusy || !remaining}
                            onClick={() => decide("deny_once")}
                          >
                            拒绝
                          </button>
                          <button
                            className="allow"
                            disabled={approvalBusy || !remaining}
                            onClick={() => decide("allow_once")}
                          >
                            仅允许本次
                          </button>
                        </div>
                      </div>
                    ) : (
                      <p className="answer">
                        {text ||
                          (denied
                            ? "已拒绝读取，正在整理可用信息…"
                            : "正在分析示例项目…")}
                        <em />
                      </p>
                    )}
                  </>
                ) : (
                  <p className="answer">
                    {r.answer ||
                      (r.status === "interrupted"
                        ? "本轮因服务重启而中断，请重新发送。"
                        : "本轮未完成，请检查模型配置或网络后重试。")}
                  </p>
                )}
                <UsageDetails
                  usage={
                    r.status === "running" && liveUsage?.rid === r.rid
                      ? liveUsage.usage
                      : r.usage
                  }
                  busy={r.status === "running"}
                />
              </article>
            ))}
          </section>
        </div>
        <footer>
          {error && (
            <div className="error" role="alert">
              {error}
              <button onClick={() => setError("")}>
                <Icon i="close" />
              </button>
            </div>
          )}
          {last?.status === "committed" && (
            <button
              className="follow"
              onClick={() => {
                edit(followText);
                input.current?.focus();
              }}
            >
              {followText} <Icon i="arrow" />
            </button>
          )}
          <div className="composer">
            <textarea
              aria-label="输入问题"
              ref={input}
              maxLength={2000}
              value={draft}
              rows={2}
              disabled={busy || saving || !sid}
              placeholder={
                busy
                  ? "正在执行本轮任务…"
                  : "输入问题，Enter 发送，Shift + Enter 换行"
              }
              onChange={(e) => edit(e.target.value)}
              onKeyDown={(e) => {
                if (
                  e.key === "Enter" &&
                  !e.shiftKey &&
                  !e.nativeEvent.isComposing
                ) {
                  e.preventDefault();
                  void send();
                }
              }}
            />
            <div>
              <span>
                <i />
                {model?.model ?? "连接模型中"}
              </span>
              <small>
                {model?.mode === "live"
                  ? "问题与示例内容将发送至模型服务"
                  : "固定演示流程 · 不调用外部 API"}
              </small>
              <button
                aria-label="发送"
                title="发送"
                disabled={busy || saving || !draft.trim() || !sid}
                onClick={send}
              >
                <Icon i="up" />
              </button>
            </div>
          </div>
        </footer>
      </main>
      <aside className="activity">
        <div className="caption">最近一轮</div>
        <Activity
          events={events}
          busy={busy}
          finished={last?.status === "committed"}
        />
      </aside>
    </div>
  );
}

createRoot(document.getElementById("root")!).render(<App />);
