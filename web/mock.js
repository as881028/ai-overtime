async function mockMR(){
  const message = document.querySelector("#message");
  try {
    const [, , repo, iid] = location.pathname.split("/");
    const base = "/api/v1/";
    const res = await fetch(base + "merge-requests");
    if (!res.ok) throw Error("請先登入管理後台。");
    const match = (await res.json()).mrs.find(m => m.repo_id === repo && String(m.iid) === iid);
    if (!match) throw Error("找不到 MR。");
    const m = await (await fetch(base + "merge-requests/" + match.id)).json();
    document.querySelector("#heading").textContent = repo + " !" + iid + " · " + m.state;
    message.textContent = [m.title, m.description, "目前版本 " + m.head_sha, m.summary].join("\n");
    document.querySelector("#patch").textContent = m.patch;
    if (m.state !== "opened") return;
    message.textContent += "\n" + (m.ready_for_final ?
      "本版已通過自動審查、必要測試與獨立 CI，等待人工確認。" : "暫緩合併 · " + m.final_blocker);
    for (const [state, label] of [["merged","模擬人工合併"],["closed","模擬關閉"]]) {
      const button = document.createElement("button");
      button.textContent = label;
      button.disabled = state === "merged" && !m.ready_for_final;
      button.onclick = async () => {
        if (!confirm(label + "此 MR？")) return;
        const response = await fetch(base + "mock-gitlab/" + m.id + "/state", {
          method:"POST", headers:{"Content-Type":"application/json", "Idempotency-Key":crypto.randomUUID()},
          body:JSON.stringify({state, head_sha:m.head_sha})
        });
        if (response.ok) location.reload();
        else message.textContent = (await response.json()).message;
      };
      document.querySelector("#actions").append(button);
    }
  } catch (error) { message.textContent = error.message; }
}
mockMR();
