import { openSession, createSession, streamAssist } from "../src/gemini-enterprise.mjs";
const ids = process.argv.slice(2);
const { ctx } = await openSession();
await Promise.all(ids.map(async (modelId) => {
  const t0 = Date.now();
  try {
    const session = await createSession(ctx);
    let text = "", thought = "", info = null, kinds = new Set();
    for await (const it of streamAssist(ctx, { session, text: "Reply with just your model name.", modelId })) {
      const a = it.streamAssistResponse?.answer;
      for (const r of a?.replies ?? []) {
        const c = r.groundedContent?.content; if (!c) continue;
        kinds.add(Object.keys(c).join("+"));
        if (c.thought) thought += c.text ?? ""; else if (c.text) text += c.text;
      }
      if (it.streamAssistResponse?.modelInfo) info = it.streamAssistResponse.modelInfo;
      if (a?.state && a.state !== "IN_PROGRESS" && a.state !== "SUCCEEDED") kinds.add("STATE:" + a.state);
    }
    console.log(JSON.stringify({ modelId, ms: Date.now() - t0, info, text: text.trim().slice(0, 80), thought: thought.length, kinds: [...kinds] }));
  } catch (e) { console.log(JSON.stringify({ modelId, error: String(e).slice(0, 300) })); }
}));
await ctx.close();
