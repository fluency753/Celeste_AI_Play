using System;
using Celeste;

namespace CelesteAI.Bridge;

/// <summary>
/// 关卡里「保存并退出」之后、从存档继续同一章之前（标题画面、选存档、载入）：观测给出 saveQuitPending，
/// 分章录像不在主菜单结束，继续时读回的新会话若正是保存时那一趟（同一章同一面、同为从章首开始、章节计时与死亡次数一致），
/// 沿用旧会话从章首录制的凭据。人类速通与 TAS 都承认保存并退出再继续的成绩（计时在菜单里不走）。
/// </summary>
internal static class SaveQuitReentry {
    private static WeakReference<Session>? from;

    internal static bool Pending => from != null;

    internal static void Begin(Session session) => from = new WeakReference<Session>(session);

    internal static void Clear() => from = null;

    /// <summary>出现了一个关卡场景：保存退出时的旧关卡还在走退出遮罩时不算；新会话是继续保存的那一趟时返回旧会话。</summary>
    internal static Session? Take(Session current) {
        if (from == null) return null;
        if (!from.TryGetTarget(out Session? previous)) {
            from = null;
            return null;
        }
        if (ReferenceEquals(previous, current)) return null;
        from = null;
        return previous.Area.SID == current.Area.SID && previous.Area.Mode == current.Area.Mode &&
               previous.StartedFromBeginning == current.StartedFromBeginning && current.InArea &&
               previous.Time == current.Time && previous.Deaths == current.Deaths
            ? previous : null;
    }
}
