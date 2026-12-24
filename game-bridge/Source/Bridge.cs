using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Diagnostics;
using System.Linq;
using System.IO;
using System.Runtime.CompilerServices;
using System.Text.Json;
using System.Threading;
using Celeste;
using Microsoft.Xna.Framework;
using Microsoft.Xna.Framework.Graphics;
using Celeste.Mod;
using Monocle;

namespace CelesteAI.Bridge;

/// <summary>
/// 桥接的核心状态机，全部在游戏主线程上运行。
/// 未接管：游戏照常运行。接管后仅章节流程空闲时冻结；菜单空闲时正常运行，收到 step 时执行指定输入，
/// 任务完成后回报并恢复对应场景的空闲策略。加载场景自动走完。
/// </summary>
internal static class Bridge {
    public const string Version = "1.30.4";
    private sealed record ChapterCapture(object? Capture);
    private static readonly System.Runtime.CompilerServices.ConditionalWeakTable<Session, ChapterCapture> chapterCaptures = new();
    private static object captureEpoch = new();
    internal static void InvalidateRecordedChapter() => captureEpoch = new();
    private static bool captureStarted;
    private static string? recordingCaptureDirectory;

    internal static bool RecordedFromChapterStart(Session session) =>
        captureStarted && lockstepEngaged && ClockServer.Connected && ClockServer.LockstepRequested &&
        recordingAudioFailure == null && chapterCaptures.TryGetValue(session, out var proof) &&
        ReferenceEquals(proof.Capture, captureEpoch);
    internal static bool RecordOnlyChapters { get; private set; }
    internal static bool ChapterRecordingEnabled => RecordOnlyChapters && RecordingAudio.Enabled;
    internal static bool RecordingChapterActive { get; private set; }
    private static bool recordingHasFrame, captureThisFrame, recordingNrt;
    private static string? recordingSid, recordingSide;
    private static bool recordingSidLookupFailed;
    // A chapter-audio reseed that failed inside the game loop. RecordingAudio
    // (resident) owns its own Error; this one is reported through the same
    // hello field until the next successful record start.
    private static string? recordingAudioFailure;
    private const int MaxPlanFrames = 60 * 60 * 10;

    public static bool Active { get => BridgeRuntime.Active; private set => BridgeRuntime.Active = value; }
    public static bool Frozen => Active && (BridgeRuntime.HoldingReload || reloadBoundaryHeld ||
        (SceneControl.FreezeWhenIdle(Engine.Scene) && job == null && !IsLoading()));
    public static bool OwnsInput => Active && reloadBoundaryHeld || SceneControl.OwnInput(Active, Engine.Scene, job != null);
    private static bool AdvanceWhenIdle => !reloadBoundaryHeld && !MapTaskBoundary.OutsideCurrentLevel() && (!SceneControl.FreezeWhenIdle(Engine.Scene) || IsLoading());
    private static bool reloadBoundaryHeld;
    public static bool FeedInputThisFrame { get => BridgeRuntime.FeedInputThisFrame; private set => BridgeRuntime.FeedInputThisFrame = value; }
    public static InputFrame CurrentInput { get => BridgeRuntime.CurrentInput; private set => BridgeRuntime.CurrentInput = value; }
    public static bool AllowMenuConfirmation(TextMenu.Item item) {
        bool allowed = job?.AllowMenuConfirmation(item) ?? true;
        // 1.28.0：关卡暂停菜单里确认「保存并退出」——记下这一章的会话，重新进入时接上录像与"从章首录制"的凭据
        if (allowed && !item.Disabled && Engine.Scene is Level { Paused: true } level &&
                ChapterResetGuard.ActionOf(item) == "save_quit")
            SaveQuitReentry.Begin(level.Session);
        return allowed;
    }
    public static bool AllowMapEntry(OuiChapterPanel panel, string? checkpoint) =>
        job?.AllowMapEntry(panel, checkpoint) ?? (!MapTaskBoundary.Bound ||
            MapTaskBoundary.Allow(StepJob.PanelDestination(panel, checkpoint), SaveData.Instance?.FileSlot));
    public static bool AllowSaveEntry(OuiFileSelectSlot slot) {
        if (job != null) return job.AllowSaveEntry(slot.SaveData, slot.FileSlot);
        if (!MapTaskBoundary.AllowSlot(slot.FileSlot)) return false;
        var session = slot.SaveData?.CurrentSession_Safe ?? slot.SaveData?.CurrentSession;
        if (session?.InArea == true && !MapTaskBoundary.Allow(session.Area, slot.FileSlot)) return false;
        return true;
    }
    public static bool AllowNewSave(OuiFileSelectSlot slot) => !MapTaskBoundary.Bound && (job?.AllowNewSave(slot.FileSlot) ?? true);
    public static bool AllowAreaEntry(AreaKey area) => job?.AllowAreaEntry(area, SaveData.Instance?.FileSlot) ??
        MapTaskBoundary.Allow(area, SaveData.Instance?.FileSlot);
    internal static bool NativeAreaEntryEnabled => job?.NativeAreaEntryEnabled == true;
    internal static bool AllowNativeAreaEntry(int slot) => job?.AllowNativeAreaEntry(slot) ?? true;
    internal static void NoteNativeAreaEntry() => job?.NoteNativeAreaEntry();
    public static bool AllowPico8Entry() => !Active || (job?.AllowPico8Entry() ?? true);

    /// <summary>接管以来推进过的总帧数（含空闲菜单和加载帧）。</summary>
    public static long Frame { get => BridgeRuntime.Frame; private set => BridgeRuntime.Frame = value; }

    private static bool engineHalted { get => BridgeRuntime.EngineHalted; set => BridgeRuntime.EngineHalted = value; }
    private static bool freeFrame { get => BridgeRuntime.FreeFrame; set => BridgeRuntime.FreeFrame = value; }
    private static StepJob? job;
    private static readonly ConcurrentQueue<Request> Inbox = new();
    private static readonly List<RenderReply> PendingRenders = new();
    // Image observations that arrived in a tick which will advance the game:
    // they are answered after that frame, so the snapshot and the image agree.
    private static readonly List<DeferredObservation> DeferredObservations = new();

    private sealed record RenderReply(long Id, Action<Utf8JsonWriter> Body, string Buffer, Scene? Scene, long Frame, StoryHudKind StoryHud);
    private sealed record DeferredObservation(long Id, JsonElement Args, bool DefaultImage);

    public static void Enqueue(Request request) => Inbox.Enqueue(request);

    public static bool CanReload() => job == null && pendingAck == null && PendingRenders.Count == 0 &&
        DeferredObservations.Count == 0 && Inbox.IsEmpty && !Playback.Running && !Playback.Done && !ReloadBoundary.Waiting;

    public static void ServiceReloadRequests() => DrainInbox();

    public static void ReleasePayloadResources() {
        Playback.Reset();
        syncTarget?.Dispose();
        syncTarget = null;
        PendingRenders.Clear();
        DeferredObservations.Clear();
        Inbox.Clear();
    }

    public static string ExportReloadState() {
        if (!CanReload()) throw new InvalidOperationException("Bridge is busy; wait for the full step and present acknowledgement");
        // Capture before transferring the short payload boundary to Runtime's
        // resident hold. No scene update can occur between export and prepare.
        var identity = ReloadBoundary.Capture();
        SetAudio(IdleAudio);
        string data = JsonSerializer.Serialize(new { schema = 1, continuousMusic, audioMode = (int)audioMode,
            sfxPausedByUs, lockstepEngaged, presentationModePending, DrawFrameMarker, idleTokens, identity,
            SceneControl.FreezeChapterSelect, SceneControl.FreezeFileSelect, SceneControl.FreezeMainMenu,
            RecordOnlyChapters, RecordingChapterActive, recordingHasFrame, recordingNrt, recordingSid, recordingSide,
            recordingAudioFailure, recordingCaptureDirectory, mapTask = MapTaskBoundary.Export() });
        reloadBoundaryHeld = false;
        return data;
    }

    public static void ImportReloadState(string data) {
        using JsonDocument document = JsonDocument.Parse(data);
        JsonElement state = document.RootElement;
        if (state.GetProperty("schema").GetInt32() != 1) throw new InvalidOperationException("Unsupported bridge reload state");
        if (state.TryGetProperty("mapTask", out var mapTask)) MapTaskBoundary.Restore(mapTask);
        if (state.TryGetProperty("identity", out var identity)) {
            ReloadBoundary.Verify(identity);
        } else {
            // Older schema-1 payloads did not export identity. The controller
            // still verifies its observation snapshot before reload_finish.
            Log.Warn("legacy reload snapshot has no game identity; controller verification is required");
        }
        continuousMusic = state.GetProperty("continuousMusic").GetBoolean();
        audioMode = (AudioMode)state.GetProperty("audioMode").GetInt32();
        sfxPausedByUs = state.GetProperty("sfxPausedByUs").GetBoolean();
        lockstepEngaged = state.GetProperty("lockstepEngaged").GetBoolean();
        presentationModePending = state.TryGetProperty("presentationModePending", out var pendingMode) && pendingMode.GetBoolean();
        DrawFrameMarker = state.GetProperty("DrawFrameMarker").GetBoolean();
        idleTokens = state.GetProperty("idleTokens").GetInt32();
        if (state.TryGetProperty("FreezeChapterSelect", out var freeze)) {
            SceneControl.FreezeChapterSelect = freeze.GetBoolean();
            SceneControl.FreezeFileSelect = state.GetProperty("FreezeFileSelect").GetBoolean();
            SceneControl.FreezeMainMenu = state.GetProperty("FreezeMainMenu").GetBoolean();
            RecordOnlyChapters = state.GetProperty("RecordOnlyChapters").GetBoolean();
            RecordingChapterActive = state.GetProperty("RecordingChapterActive").GetBoolean();
            recordingHasFrame = state.GetProperty("recordingHasFrame").GetBoolean();
            recordingNrt = state.GetProperty("recordingNrt").GetBoolean();
            recordingSid = state.GetProperty("recordingSid").GetString();
            recordingSide = state.GetProperty("recordingSide").GetString();
            // 1.9.0 payloads predate this field.
            recordingAudioFailure = state.TryGetProperty("recordingAudioFailure", out var failure) &&
                failure.ValueKind == JsonValueKind.String ? failure.GetString() : null;
            recordingCaptureDirectory = state.TryGetProperty("recordingCaptureDirectory", out var directory) &&
                directory.ValueKind == JsonValueKind.String ? directory.GetString() : null;
        } else {
            // Legacy payloads left menus running. Do not change an in-flight
            // recording's menu behavior merely by reloading the bridge.
            SceneControl.FreezeChapterSelect = SceneControl.FreezeFileSelect = SceneControl.FreezeMainMenu = false;
        }
    }

    // ---- 每个节拍的入口 ----

    public static void Tick(Action runOriginal) {
        ModHud.ReportStatus(Active, lockstepEngaged, Frame, ClockServer.Connected, RecordingAudio.Enabled, Frozen, OwnsInput);
        DrainInbox();
        SyncInputOwnership();
        FlushPendingAck();
        UpdateLoopMode();

        if (!Active) {
            runOriginal();
            FlushDeferredObservations();
            return;
        }
        // 规划回放的最后一帧已经在上一个节拍画出来了：回复主控
        if (Playback.Done) {
            Playback.Finish();
        }

        long before = Frame;
        long replayBefore = Playback.StepCount;
        if (lockstepEngaged) {
            LockstepTick(runOriginal);
        } else {
            NormalTick(runOriginal);
        }
        UpdateAudio(Frame != before, Playback.StepCount != replayBefore);
        // This tick's frame is final; its draw follows this update.
        FlushDeferredObservations();
    }

    /// <summary>
    /// An idle advance would make an image requested earlier for this frame
    /// impossible to attach. Hold that idle frame once until the draw answers it.
    /// Such renders only outlive their tick when a draw was skipped (fixed-step
    /// catch-up) or a step finished before this tick's idle decision; new
    /// observations are deferred instead. Holding a given frame only once keeps
    /// back-to-back immediate replies from starving a running menu or loader.
    /// </summary>
    private static bool LivePendingRender =>
        PendingRenders.Exists(pending => pending.Frame == Frame && ReferenceEquals(pending.Scene, Engine.Scene));
    private static long idleHoldFrame = -1;
    private static bool ShouldIdleAdvance() {
        if (!AdvanceWhenIdle) return false;
        if (!LivePendingRender || idleHoldFrame == Frame) return true;
        idleHoldFrame = Frame;
        return false;
    }
    private static bool TickMayAdvance => Active && !BridgeRuntime.HoldingReload && (job != null || AdvanceWhenIdle);

    private static void FlushDeferredObservations() {
        if (DeferredObservations.Count == 0) return;
        DeferredObservation[] ready = DeferredObservations.ToArray();
        DeferredObservations.Clear();
        foreach (DeferredObservation observation in ready) {
            try {
                SendObservation(observation.Id, observation.Args, observation.DefaultImage, allowDefer: false);
            } catch (Exception ex) {
                IpcServer.Send(Reply.Error(observation.Id, $"{ex.GetType().Name}: {ex.Message}"));
            }
        }
    }

    // ---- 普通节拍：每个游戏循环推进 FramesPerTick 帧 ----

    private static void NormalTick(Action runOriginal) {
        if (job?.CheckChapterLoaded() == true) {
            FinishJob();
            Halt(runOriginal);
            return;
        }
        if (job == null) {
            if (ShouldIdleAdvance()) {
                AdvanceFrame(runOriginal, InputFrame.Neutral, feedInput: OwnsInput);
            } else {
                Halt(runOriginal);
                // 规划回放：游戏不推进，这个节拍照常重画（回放镜头与路线在渲染钩子里画）
                if (!AdvanceWhenIdle && Playback.Running && Engine.Scene is Level level) {
                    Playback.Step(level);
                }
            }
            return;
        }

        // Lockstep itself advances one frame. Keep a pending recorded job at
        // that limit even if the clock disconnects and the loop falls back.
        int budget = captureStarted || RecordingAudio.Enabled ? 1 : Math.Clamp(job.FramesPerTick, 1, 600);
        for (int i = 0; i < budget && job != null; i++) {
            if (i > 0) {
                PollPlatformEventsSafe();
            }
            if (job.WaitingForReloadSave) {
                Halt(runOriginal);
                job.CheckChapterLoaded();
                if (job.Finished) FinishJob();
                break;
            }
            if (IsLoading() || job.AutomaticReloadLoading) {
                AdvanceFrame(runOriginal, InputFrame.Neutral);
                job.LoadingFrames++;
                job.CheckChapterLoaded();
                if (job.Finished) FinishJob();
                continue;
            }
            if (!job.AllowNextInput()) {
                FinishJob();
                break;
            }
            AdvanceFrame(runOriginal, job.NextInput());
            job.AfterFrame(Frame);
            if (job.Finished) {
                FinishJob();
            }
        }
    }

    // ---- 锁步节拍：录制时由 OBS 的视频节拍驱动，每个令牌推进一帧 ----

    private static bool lockstepEngaged;
    private static long? pendingAck;
    private static bool pendingAckReplay;
    private static bool pendingAckCapture;
    private static readonly Stopwatch SinceAdvance = Stopwatch.StartNew();
    private enum AudioMode { Playing, Frozen, MusicOnly }
    private static AudioMode audioMode = AudioMode.Playing;
    private static bool sfxPausedByUs;
    private static bool continuousMusic;
    private static AudioMode IdleAudio => continuousMusic ? AudioMode.MusicOnly : AudioMode.Frozen;
    /// <summary>停住后第几个节拍暂停声音（见 LockstepTick）；idleTokens 是自上一帧以来没有推进的节拍数。</summary>
    private const int FreezeAfterIdleTokens = 2;
    private static int idleTokens;
    // 规划回放时只放音乐：音效、界面音效与音乐里的短促音效（stings）暂停
    private static readonly string[] SfxBuses = { "bus:/gameplay_sfx", "bus:/ui_sfx", "bus:/music/stings" };

    // OBS 的采集钩子要等游戏呈现一次画面才接得上，每次尝试只等一两个节拍、隔四秒再试。停住时不重画就一直接不上，
    // 之后推进的帧在录像里全是黑的（OBS 刚启动、游戏又一直停着时）。插件报告还没接上（状态里的 capture 为 false）时：
    // 停住也照常重画，要录的帧先等它接上；等满 CaptureWaitMs 仍接不上就照常推进，不把试玩卡死。
    private static double CaptureWaitMs = 15000;
    private static readonly Stopwatch CaptureWait = new();
    private static string? captureStatus;
    private static bool captureMissing;
    private static bool captureWaitExpired;

    /// <summary>录制中 OBS 有没有接到游戏画面。插件每次报告都是新字符串，只在换了时解析一次。</summary>
    private static bool CaptureMissing() {
        string? status = ClockServer.PluginStatus;
        if (!ReferenceEquals(status, captureStatus)) {
            captureStatus = status;
            captureMissing = false;
            try {
                using JsonDocument plugin = JsonDocument.Parse(status ?? "{}");
                captureMissing = plugin.RootElement.ValueKind == JsonValueKind.Object &&
                    plugin.RootElement.TryGetProperty("capture", out JsonElement capture) && capture.ValueKind == JsonValueKind.False;
            } catch (JsonException) { /* 旧插件或坏行：当作没报告 */ }
        }
        return lockstepEngaged && captureMissing;
    }

    /// <summary>这个节拍要不要先等 OBS 接上游戏画面。接上以后重新计时。</summary>
    private static bool HoldForCapture() {
        if (!CaptureMissing()) {
            CaptureWait.Reset();
            captureWaitExpired = false;
            return false;
        }
        if (captureWaitExpired || RecordOnlyChapters && !RecordingChapterActive) return false;
        CaptureWait.Start();
        if (CaptureWait.Elapsed.TotalMilliseconds < CaptureWaitMs) return true;
        captureWaitExpired = true;
        Log.Warn($"OBS game capture still has no picture after {CaptureWaitMs / 1000:0} s; frames advance without it");
        return false;
    }

    /// <summary>录制校准用：在画面左下角画出帧号条码（只在校准时打开）。</summary>
    public static bool DrawFrameMarker;

    private static void LockstepTick(Action runOriginal) {
        if (job?.CheckChapterLoaded() == true) {
            FinishJob();
            ClockServer.AcknowledgeIdle();
            HaltWithoutDrawing(runOriginal);
            return;
        }
        if (job != null && !job.AllowNextInput()) FinishJob();
        if (job?.WaitingForReloadSave == true) {
            ClockServer.AcknowledgeIdle();
            HaltWithoutDrawing(runOriginal);
            job.CheckChapterLoaded();
            if (job.Finished) FinishJob();
            return;
        }
        // A loading scene advances only through the idle decision, so a live
        // image request also holds a playback that is waiting for a loader.
        bool wantsFrame = !HoldForCapture() && (job != null || ShouldIdleAdvance() || (Playback.Running && !IsLoading()));
        // 没有要推进的帧时也要及时回复令牌；等待令牌的同时限制空转的循环频率
        if (!ClockServer.TryTakeToken(wantsFrame ? 6 : 3, out long token)) {
            HaltWithoutDrawing(runOriginal);
            return;
        }
        if (!wantsFrame) {
            ClockServer.Send($"N {token}");
            // 游戏停住后的第 FreezeAfterIdleTokens 个节拍暂停声音（放在这个节拍的 Audio.Update 之前）。
            // 第一个节拍就暂停时，暂停正好卡在上一帧那 1/60 秒的末尾，FMOD 按混音块生效有十几毫秒的抖动，
            // 约四分之一的接缝里上一帧末尾被截成静音（实测 3–19 毫秒，听得出断口）；晚一个节拍留出余量，
            // 代价是每个接缝跳过约一帧长度的音乐（接缝两边有 2 毫秒淡出淡入，听不出来）。
            // 更早的做法是等 60 毫秒才暂停，每个接缝丢约 50 毫秒
            if (++idleTokens >= FreezeAfterIdleTokens) SetAudio(IdleAudio);
            HaltWithoutDrawing(runOriginal);
            return;
        }
        idleTokens = 0;
        // OBS 的游戏采集钩子最多每 1/120 秒拷贝一次画面，离上一次呈现太近的那次呈现不会被拷贝：
        // 停住时不重画（见 HaltWithoutDrawing），推进前再确认离上一次呈现已超过这个间隔
        WaitSincePresent(MinPresentGapMs);
        if (job == null && Playback.Running && !IsLoading()) {
            // 规划回放的一帧：不推进游戏，只重画；回复里章节计时记为 -1，录像对账时与游玩帧分开。
            // 声音在这一帧的 Audio.Update 之前恢复（只放音乐），从这一帧开头就有声音
            SetAudio(AudioMode.MusicOnly);
            Halt(runOriginal);
            if (Engine.Scene is Level level) Playback.Step(level);
            // A replay frame is a published movie/PCM frame too: it is filtered
            // like a game frame, and the first one of a chapter-only piece seeds
            // the recording mixers exactly as a first game frame would.
            bool captureReplay = !RecordOnlyChapters || RecordingChapterActive;
            if (captureReplay) {
                BeginCapturedFrame();
                // 录像声音：完整版音轨跟着这一帧推进（只放音乐），纯享版音轨不推进（见 RecordingAudio）
                RecordingAudio.AdvanceReplay();
            }
            pendingAck = token;
            pendingAckReplay = captureReplay;
            pendingAckCapture = captureReplay;
            return;
        }
        // 推进之前恢复声音：恢复的指令在这一帧的 Audio.Update 里生效，这一段从第一帧开头就有声音
        //（之前在推进之后才恢复，要到第二帧才有声音，每段开头多一帧静音）
        SetAudio(AudioMode.Playing);
        if (IsLoading() || job?.AutomaticReloadLoading == true) {
            AdvanceFrame(runOriginal, InputFrame.Neutral);
            if (job != null) {
                job.LoadingFrames++;
                job.CheckChapterLoaded();
                if (job.Finished) FinishJob();
            }
        } else if (job != null) {
            AdvanceFrame(runOriginal, job.NextInput());
            job.AfterFrame(Frame);
            if (job.Finished) {
                FinishJob();
            }
        } else {
            AdvanceFrame(runOriginal, InputFrame.Neutral, feedInput: OwnsInput);
        }
        pendingAckCapture = captureThisFrame;
        pendingAck = token; // 这一帧画到屏幕上之后（EndDraw）再回复，OBS 下一次渲染就能采到它
    }

    /// <summary>游戏把这一帧呈现到屏幕之后调用（FNA Game.EndDraw）。</summary>
    public static void AfterPresent() {
        if (pendingAck != null) {
            WaitForGpu();
        }
        FlushPendingAck();
        SincePresent.Restart();
    }

    private static RenderTarget2D? syncTarget;
    private static readonly Color[] SyncPixel = new Color[1];
    private static bool gpuSyncFailed;

    /// <summary>
    /// 等显卡把这一帧（以及 OBS 游戏采集钩子在 Present 里做的拷贝）真正做完再回复，否则 OBS 偶尔采到上一帧
    /// （实测约 2%）。做法是读回一个 1×1 渲染目标：读回要等同一设备上之前的命令全部执行完。
    /// 不能读后备缓冲：FNA3D 读后备缓冲时每次新建一块整屏大小的暂存纹理且不释放（每帧泄漏约 8 MB）；
    /// 渲染目标的暂存纹理会被缓存复用，没有泄漏。
    /// </summary>
    private static void WaitForGpu() {
        if (gpuSyncFailed) return;
        try {
            syncTarget ??= new RenderTarget2D(Engine.Instance.GraphicsDevice, 1, 1);
            syncTarget.GetData(SyncPixel);
        } catch (Exception ex) {
            gpuSyncFailed = true;
            Log.Warn($"GPU sync for lockstep failed, OBS may capture the previous frame: {ex.Message}");
        }
    }

    private const double MinPresentGapMs = 9.0;
    private static readonly Stopwatch SincePresent = Stopwatch.StartNew();

    private static void WaitSincePresent(double ms) {
        // Thread.Sleep 的精度不够（可能睡 15 毫秒），这里只差几毫秒，直接空转等待
        while (SincePresent.Elapsed.TotalMilliseconds < ms) {
            Thread.SpinWait(200);
        }
    }

    /// <summary>锁步时停住的节拍不重画：画面保持上一帧，也不占用 OBS 采集钩子的拷贝间隔。有截图请求、
    /// 或 OBS 还没接上游戏画面时照常画。</summary>
    private static void HaltWithoutDrawing(Action runOriginal) {
        Halt(runOriginal);
        if (PendingRenders.Count > 0) return;
        if (CaptureMissing() && SincePresent.Elapsed.TotalMilliseconds >= MinPresentGapMs) return;
        // 游戏内 HUD 有新内容时（思考语句、计时）隔一会儿重画一次：离上一次呈现至少 50 毫秒，
        // 不会顶掉 OBS 还没采到的上一个游玩帧；这次呈现没有时钟令牌，插件不录它
        if (ModHud.RedrawDue && SincePresent.Elapsed.TotalMilliseconds >= 50) {
            ModHud.NoteIdleDraw();
            return;
        }
        Engine.Instance.SuppressDraw();
    }

    private static void FlushPendingAck() {
        if (pendingAck is not { } token) return;
        if (!pendingAckCapture) {
            pendingAck = null;
            pendingAckReplay = false;
            ClockServer.Send($"N {token}");
            return;
        }
        RecordingAudio.Publish(token, pendingAckReplay);
        pendingAck = null;
        long ticks = pendingAckReplay ? -1 : Engine.Scene is Level level ? level.Session.Time : 0;
        pendingAckReplay = false;
        ClockServer.Send($"F {token} {Frame} {ticks}");
    }

    private static bool presentationModePending;

    /// <summary>时钟模式立即切换；窗口恢复后再改变会重建后备缓冲的 VSync 设置。</summary>
    private static void UpdateLoopMode() {
        bool want = Active && ClockServer.Connected && ClockServer.LockstepRequested;
        bool changed = want != lockstepEngaged;
        if (changed) {
            lockstepEngaged = want;
            if (!want) captureEpoch = new();
            Engine.Instance.IsFixedTimeStep = !want;
            presentationModePending = true;
            Log.Info($"lockstep {(want ? "engaged" : "released")}");
        }
        if (!presentationModePending) return;
        try {
            // ApplyChanges resets FNA3D's D3D11 swap chain using the client size.
            // A minimized window can leave it stuck at a tiny render target.
            bool minimized = (SDL2.SDL.SDL_GetWindowFlags(Engine.Instance.Window.Handle) &
                (uint)SDL2.SDL.SDL_WindowFlags.SDL_WINDOW_MINIMIZED) != 0;
            if (!TakePresentationUpdate(minimized)) {
                if (changed) Log.Info("lockstep presentation deferred while window is minimized");
                return;
            }
            bool vsync = !want && global::Celeste.Settings.Instance.VSync;
            bool currentVsync = Engine.Instance.GraphicsDevice.PresentationParameters.PresentationInterval != PresentInterval.Immediate;
            if (Engine.Graphics.SynchronizeWithVerticalRetrace == vsync && currentVsync == vsync) return;
            Engine.Graphics.SynchronizeWithVerticalRetrace = vsync;
            Engine.Graphics.ApplyChanges();
            Log.Info($"lockstep presentation applied (VSync={vsync})");
        } catch (Exception ex) {
            presentationModePending = false;
            Log.Warn($"switching game loop mode failed: {ex.Message}");
        }
    }

    internal static bool TakePresentationUpdate(bool windowMinimized) {
        if (windowMinimized || !presentationModePending) return false;
        presentationModePending = false;
        return true;
    }

    /// <summary>游戏冻结时声音也冻结：超过 60 毫秒没有推进就暂停 FMOD 主总线，推进时立即恢复。
    /// 录制（锁步）时更精确：停住后的第二个节拍暂停、推进前恢复（见 LockstepTick），这里只是兜底。
    /// 规划回放的帧里音乐照常播放（音效暂停）。录像声音另有两条独立音轨（RecordingAudio）：完整版音轨在回放帧里
    /// 同样只放音乐、随帧推进；纯享版音轨只随真实游玩帧推进，去掉回放之后音乐依然连贯。</summary>
    private static void UpdateAudio(bool advanced, bool replayed) {
        if (advanced) {
            SinceAdvance.Restart();
            SetAudio(AudioMode.Playing);
        } else if (replayed) {
            SinceAdvance.Restart();
            SetAudio(AudioMode.MusicOnly);
        } else if (audioMode != IdleAudio && SinceAdvance.ElapsedMilliseconds > 60) {
            SetAudio(IdleAudio);
        }
    }

    private static void SetAudio(AudioMode mode) {
        if (mode == audioMode) return;
        try {
            switch (mode) {
                case AudioMode.Playing:
                    // 先在主总线还停着时恢复音效总线，再放开主总线，免得音效先冒出来
                    if (sfxPausedByUs) {
                        foreach (string bus in SfxBuses) Audio.BusPaused(bus, false);
                        sfxPausedByUs = false;
                    }
                    Audio.BusPaused("bus:/", false);
                    break;
                case AudioMode.MusicOnly:
                    if (!sfxPausedByUs) {
                        foreach (string bus in SfxBuses) Audio.BusPaused(bus, true);
                        sfxPausedByUs = true;
                    }
                    Audio.BusPaused("bus:/", false);
                    break;
                case AudioMode.Frozen:
                    Audio.BusPaused("bus:/", true);
                    break;
            }
        } catch (Exception ex) {
            Log.Warn($"audio mode {mode} failed: {ex.Message}");
        }
        audioMode = mode;
    }

    /// <summary>这一帧画完要截图回复（观测）：规划回放这一帧不换镜头、不画线。</summary>
    public static bool CapturePending => PendingRenders.Count > 0;
    internal static bool WantsStoryHudImage => PendingRenders.Exists(pending => pending.Buffer != "gameplay" && pending.StoryHud != StoryHudKind.None
        && pending.Frame == Frame && ReferenceEquals(pending.Scene, Engine.Scene));

    /// <summary>绘制完成后调用：处理需要截图的回复。</summary>
    public static void AfterRender() {
        if (PendingRenders.Count == 0) {
            return;
        }
        foreach (RenderReply pending in PendingRenders) {
            var capture = pending.Frame == Frame && ReferenceEquals(pending.Scene, Engine.Scene)
                ? FrameGrabber.CapturePngBase64(pending.Buffer, pending.StoryHud != StoryHudKind.None)
                : new FrameGrabber.Capture(null, null, "截图前游戏场景或帧已改变，本次不附错帧图片，请重新观测。");
            bool mapPanel = pending.Buffer != "gameplay" && pending.StoryHud == StoryHudKind.MapMenu;
            if (mapPanel && !capture.StoryHud && capture.Image != null)
                capture = new FrameGrabber.Capture(null, null, "游戏内选章面板的截图暂不可用，请重新观测。");
            IpcServer.Send(Reply.Ok(pending.Id, w => {
                pending.Body(w);
                w.WriteString("imageScope", mapPanel ? "map_menu" : capture.StoryHud ? "story_hud" : "world");
                if (capture.StoryHud && pending.StoryHud == StoryHudKind.MiniDialogue)
                    w.WriteBoolean("imageMiniDialogueOnly", true);
                if (capture.Image != null) {
                    w.WriteString("imageFormat", capture.Format);
                    w.WriteString("image", capture.Image);
                } else {
                    w.WriteNull("image");
                    w.WriteString("imageError", capture.Error);
                }
            }));
        }
        PendingRenders.Clear();
    }

    public static void Deactivate() {
        reloadBoundaryHeld = false;
        MapTaskBoundary.Clear();
        RecordingAudio.Stop();
        if (job != null) {
            job.Cancel();
            FinishJob();
        }
        if (!Active) {
            return;
        }
        PracticeSaves.Clear();
        InputInjector.Uninstall();
        Playback.Reset();
        SetAudio(AudioMode.Playing);
        DrawFrameMarker = false;
        Active = false;
        engineHalted = true;
        FeedInputThisFrame = false;
        CurrentInput = InputFrame.Neutral;
        Log.Info("bridge deactivated");
    }

    // ---- 帧推进 ----

    private static void Halt(Action runOriginal) {
        engineHalted = true;
        FeedInputThisFrame = false;
        runOriginal(); // Engine.Update 会在 MInput.Update 之后直接返回
    }

    private static void SyncInputOwnership() {
        BridgeRuntime.InputOwned = OwnsInput;
        if (OwnsInput) InputInjector.Install();
        else InputInjector.Uninstall();
    }

    private static void AdvanceFrame(Action runOriginal, InputFrame input, bool feedInput = true) {
        SyncInputOwnership();
        engineHalted = false;
        freeFrame = !OwnsInput;
        FeedInputThisFrame = feedInput;
        CurrentInput = input;
        var chapterBefore = (Engine.Scene as Level)?.Session;
        bool atChapterStart = chapterBefore?.Time == 0;
        try {
            runOriginal();
            // 保存并退出后回到标题与选存档、再从存档继续同一章：分章录像不在主菜单结束（菜单画面照录），见 SaveQuitReentry
            if (Engine.Scene is Overworld or GameLoader) RecordingChapterActive = RecordingChapterActive && SaveQuitReentry.Pending;
            else if (SceneControl.ChapterScene(Engine.Scene)) RecordingChapterActive = true;
            captureThisFrame = !RecordOnlyChapters || RecordingChapterActive;
            if (Engine.Scene is Level { Session: { } chapter }) {
                // 从存档继续的是保存并退出时的那一趟（读回的新会话）：沿用它从章首录制的凭据
                if (SaveQuitReentry.Take(chapter) is { } previous && chapterCaptures.TryGetValue(previous, out var proof))
                    chapterCaptures.AddOrUpdate(chapter, proof);
                chapterCaptures.GetValue(chapter, current => new ChapterCapture(
                    captureThisFrame && captureStarted && lockstepEngaged && current.StartedFromBeginning &&
                    (ReferenceEquals(chapterBefore, current) ? atChapterStart : current.Time == 0)
                    ? captureEpoch : null));
            }
            MapTaskBoundary.SampleScene(Engine.Scene);
            job?.NoteScene(Engine.Scene);
            if (captureThisFrame) {
                BeginCapturedFrame();
                RecordingAudio.Advance();
            }
        } finally {
            engineHalted = true;
            freeFrame = false;
            FeedInputThisFrame = false;
            Frame++;
            SyncInputOwnership();
        }
    }

    /// <summary>
    /// Called before the first PCM of every published frame, game or planning
    /// replay. The first frame of a chapter-only piece reseeds the recording
    /// mixers; that runs inside Celeste.Update and must never throw there.
    /// </summary>
    private static void BeginCapturedFrame() {
        if (RecordOnlyChapters && !recordingHasFrame && recordingNrt && RecordingAudio.Enabled) {
            // No movie/PCM frame exists yet: discard menu one-shots and
            // seed the current live scene before its first recorded frame.
            try {
                RecordingAudio.Stop();
                RecordingAudio.Start(Audio.System, Path.Combine(Engine.ContentDirectory, "FMOD", "Desktop"), RuntimeModule.Settings.ClockPort);
            } catch (Exception ex) {
                // Without mixers no PCM slot is published for this token, so the
                // OBS plugin fails the capture instead of substituting live audio;
                // hello's record_audio_error tells the controller why.
                recordingAudioFailure = "chapter recording audio could not be reseeded: " + ex.Message;
                Log.Error(recordingAudioFailure + "\n" + ex);
                try {
                    RecordingAudio.Stop();
                } catch (Exception stopError) {
                    Log.Error("stopping recording audio after a failed reseed also failed: " + stopError.Message);
                }
            }
        }
        // The chapter identity only feeds the chapter-only playlist (hello's
        // record_chapter_sid). This also runs inside Celeste.Update, so a failed
        // lookup is logged once and retried on a later frame, never thrown.
        if (RecordOnlyChapters && recordingSid == null && SceneControl.ChapterScene(Engine.Scene)) {
            try {
                var chapter = ReloadBoundary.Capture().session;
                recordingSid = chapter?.sid; recordingSide = chapter?.side;
            } catch (Exception ex) {
                if (!recordingSidLookupFailed) Log.Error("chapter recording identity unavailable: " + ex.Message);
                recordingSidLookupFailed = true;
            }
        }
        recordingHasFrame = true;
    }

    private static void FinishJob() {
        StepJob finished = job!;
        job = null;
        SyncInputOwnership();
        byte[] result = Reply.Object(finished.WriteResult);
        byte[] obs = Reply.Object(w => StateExtractor.WriteSnapshot(w, finished.Snapshot));
        void Body(Utf8JsonWriter w) {
            w.WritePropertyName("result");
            w.WriteRawValue(result, skipInputValidation: true);
            w.WritePropertyName("obs");
            w.WriteRawValue(obs, skipInputValidation: true);
        }
        if (finished.WantImage) {
            PendingRenders.Add(new RenderReply(finished.RequestId, Body, finished.Buffer, Engine.Scene, Frame,
                StoryText.VisibleStoryHud(Engine.Scene)));
        } else {
            IpcServer.Send(Reply.Ok(finished.RequestId, Body));
        }
    }

    internal static bool IsLoading() => Engine.Scene switch {
        Level level => level.Paused && UserIO.Saving,
        OverworldLoader loader => !ReloadBoundary.LoaderPresentation(loader),
        LevelLoader or LevelExit or GameLoader => true,
        _ => false,
    };

    // 一个节拍推进多帧时，手动处理窗口事件，避免窗口"未响应"（同 CelesteTAS）
    private static void PollPlatformEventsSafe() {
        try {
            PollPlatformEvents();
        } catch (Exception) {
            // FNA 版本不同导致签名不匹配时忽略
        }
    }

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static void PollPlatformEvents() {
        Engine game = Engine.Instance;
        Microsoft.Xna.Framework.FNAPlatform.PollEvents(game, ref game.currentAdapter, game.textInputControlDown, ref game.textInputSuppress);
    }

    // ---- 指令处理 ----

    private static void DrainInbox() {
        while (Inbox.TryDequeue(out Request? request)) {
            try {
                Handle(request);
            } catch (Exception ex) {
                IpcServer.Send(Reply.Error(request.Id, $"{ex.GetType().Name}: {ex.Message}"));
            }
        }
    }

    /// <summary>游戏正在使用的常驻核心 DLL 路径（主控热重载前据此核对核心构建是否相同）。</summary>
    private static string? RuntimeDllPath() {
        EverestModuleMetadata? meta = RuntimeModule.Instance?.Metadata;
        if (string.IsNullOrEmpty(meta?.PathDirectory) || string.IsNullOrEmpty(meta.DLL) || !string.IsNullOrEmpty(meta.PathArchive)) return null;
        try {
            return Path.GetFullPath(Path.Combine(meta.PathDirectory, meta.DLL));
        } catch (Exception) {
            return null;
        }
    }

    private static void Handle(Request req) {
        JsonElement a = req.Args;
        if (reloadBoundaryHeld && req.Cmd is not ("hello" or "observe" or "areas" or "reload_boundary" or "cancel" or "deactivate"))
            throw new InvalidOperationException("Bridge reload boundary is held; no game operation was executed");
        switch (req.Cmd) {
            case "reload_boundary":
                if (!Active) throw new InvalidOperationException("Bridge is not active");
                bool enabled = a.GetProperty("enabled").GetBoolean();
                bool acquired = !enabled || reloadBoundaryHeld || CanReload();
                if (acquired) reloadBoundaryHeld = enabled;
                IpcServer.Send(Reply.Ok(req.Id, w => {
                    w.WriteBoolean("acquired", acquired);
                    w.WriteBoolean("enabled", reloadBoundaryHeld);
                    w.WriteNumber("frame", Frame);
                }));
                break;
            case "hello":
                IpcServer.Send(Reply.Ok(req.Id, w => {
                    w.WriteString("bridge", Version);
                    w.WriteBoolean("reload_boundary_control", true);
                    w.WriteBoolean("menu_prompt_stop", true);
                    w.WriteBoolean("reload_boundary_active", reloadBoundaryHeld);
                    ReloadBoundary.Write(w);
                    w.WriteNumber("process_id", Environment.ProcessId);
                    w.WriteStartArray("input_formats");
                    w.WriteStringValue("celeste_ai"); w.WriteStringValue("celeste_tas");
                    w.WriteEndArray();
                    w.WriteString("tas_keys", "LRUDJKXCZVGHSQNO");
                    w.WriteBoolean("tas_analog", false);
                    w.WriteBoolean("raw_stick", true);   // A:x:y 摇杆原值（1.26.0）
                    w.WriteBoolean("save_quit_reentry", true);   // 保存并退出再继续同一章：观测的 saveQuitPending、录像不断（1.28.0）
                    w.WriteBoolean("tas_script_commands", false);
                    w.WriteStartArray("console_commands");   // 只放行的游戏控制台命令：解锁与心数（1.29.0）
                    foreach (string command in ConsoleCommands.Allowed) w.WriteStringValue(command);
                    w.WriteEndArray();
                    w.WriteString("everest", Everest.VersionString);
                    w.WriteBoolean("active", Active);
                    w.WriteBoolean("frozen", Frozen);
                    w.WriteBoolean("input_owned", OwnsInput);
                    w.WriteString("freeze_scope", "configured-menus");
                    w.WriteNumber("chapter_recording", 1);
                    w.WriteBoolean("record_chapter_active", RecordingChapterActive);
                    w.WriteString("record_chapter_sid", recordingSid);
                    w.WriteString("record_chapter_side", recordingSide);
                    w.WriteBoolean("freeze_chapter_select", SceneControl.FreezeChapterSelect);
                    w.WriteBoolean("freeze_file_select", SceneControl.FreezeFileSelect);
                    w.WriteBoolean("freeze_main_menu", SceneControl.FreezeMainMenu);
                    w.WriteNumber("frame", Frame);
                    w.WriteString("scene", Engine.Scene?.GetType().Name ?? "none");
                    w.WriteBoolean("continuous_music", continuousMusic);
                    w.WriteString("audio_mode", audioMode.ToString());
                    w.WriteBoolean("record_audio_nrt", true);
                    w.WriteBoolean("record_audio_mod_banks", true);
                    w.WriteNumber("bridge_reload", BridgeRuntime.Ready ? 1 : 0);
                    w.WriteNumber("runtime_contract", BridgeRuntime.ContractVersion);
                    w.WriteBoolean("reload_scene_modes", BridgeRuntime.SupportsSceneReloadModes);
                    w.WriteBoolean("reload_origin_scene_hold", BridgeRuntime.SupportsOriginSceneHold);
                    w.WriteBoolean("reload_hold", BridgeRuntime.HoldingReload);
                    w.WriteString("runtime_version", RuntimeModule.Instance?.Metadata?.VersionString);
                    w.WriteString("runtime_path", RuntimeDllPath());
                    // 受控重载后 Everest 会按玩家设置重建按键；核心应已重新套用桥接绑定，这里报告实际生效的结果
                    string[] bindingMismatches = InputInjector.BindingMismatches();
                    w.WriteBoolean("input_reinit_guard", InputInjector.ReinitializeHooked);
                    w.WriteBoolean("input_bindings_installed", InputInjector.Installed);
                    w.WriteBoolean("input_bindings_ok", bindingMismatches.Length == 0);
                    w.WriteStartArray("input_binding_mismatches");
                    foreach (string mismatch in bindingMismatches) w.WriteStringValue(mismatch);
                    w.WriteEndArray();
                    w.WriteNumber("input_bindings_reapplied", InputInjector.Reapplied);
                    w.WriteBoolean("mod_hud", true);
                    w.WriteNumber("record_audio_tracks", RecordingAudio.TrackCount);
                    w.WriteBoolean("create_save", true);
                    w.WriteBoolean("checkpoints", true);
                    w.WriteNumber("campaign_catalog", CampaignCatalog.Format);
                    w.WriteBoolean("map_task", MapEntryGuard.Available);
                    w.WriteBoolean("load_room_modes", true);
                    w.WriteBoolean("speedrun_practice_room", true);
                    w.WriteBoolean("speedrun_goto_room", true);
                    w.WriteBoolean("speedrun_recorded_attempt", true);
                    w.WriteBoolean("practice_savestate", PracticeSaves.Available);
                    w.WriteString("speedrun_tool_hotkeys", SpeedrunToolHotkeys.State);
                    w.WriteBoolean("stop_rooms", true);
                    w.WriteBoolean("entry_guard", MapEntryGuard.Available);
                    w.WriteBoolean("map_entry_set", MapEntryGuard.Available);
                    w.WriteBoolean("chapter_loaded_stop", true);
                    w.WriteBoolean("reload_ready_stop", true);
                    w.WriteBoolean("chapter_reset_guard", ChapterResetGuard.Available);
                    w.WriteBoolean("settings_menu_guard", ChapterResetGuard.SettingsAvailable);
                    w.WriteBoolean("pico8_entry_guard", Hooks.Pico8GuardAvailable);
                    w.WriteNumber("action_policy", ChapterResetGuard.Available && MapEntryGuard.Available ? ActionPolicy.Version : 0);
                    w.WriteBoolean("dialog_choices", true);
                    w.WriteBoolean("story_text", true);
                    w.WriteBoolean("memorial_text", true);
                    w.WriteBoolean("story_input", true);
                    w.WriteBoolean("story_decision", true);
                    // Native story HUD pixels need both screen-target hooks; without
                    // them a story observation in a Level carries the world image.
                    w.WriteBoolean("story_hud_capture", FrameGrabber.CaptureHookAvailable);
                    w.WriteBoolean("story_hud_capture_level", FrameGrabber.CaptureHookAvailable && FrameGrabber.LevelCaptureHookAvailable);
                    w.WriteBoolean("record_audio_active", RecordingAudio.Enabled);
                    w.WriteNumber("record_audio_frames", RecordingAudio.RenderedFrames);
                    w.WriteNumber("record_audio_replay_frames", RecordingAudio.ReplayFrames);
                    w.WritePropertyName("record_audio_diagnostics");
                    JsonSerializer.Serialize(w, RecordingAudio.Diagnostics);
                    if (Audio.CurrentMusicEventInstance is { } music && music.getTimelinePosition(out int musicPosition) == FMOD.RESULT.OK) {
                        w.WriteNumber("live_music_ms", musicPosition);
                        if (RecordingAudio.PositionFor(music) is { } recordingPosition)
                            w.WriteNumber("record_music_ms", recordingPosition);
                        if (RecordingAudio.FullPositionFor(music) is { } fullPosition)
                            w.WriteNumber("record_music_full_ms", fullPosition);
                    }
                    if ((RecordingAudio.Error ?? recordingAudioFailure) is { } audioError) w.WriteString("record_audio_error", audioError);
                    w.WriteStartObject("clock");
                    w.WriteNumber("port", RuntimeModule.Settings.ClockPort);
                    w.WriteBoolean("connected", ClockServer.Connected);
                    w.WriteBoolean("lockstep", lockstepEngaged);
                    w.WriteBoolean("capture_wait_expired", captureWaitExpired);
                    w.WritePropertyName("plugin");
                    if (ClockServer.PluginStatus is { } status && IsJson(status)) w.WriteRawValue(status, skipInputValidation: true);
                    else w.WriteNullValue();
                    w.WriteEndObject();
                }));
                break;

            case "record":
                // 转给 OBS 插件：{"action": "start" | "stop", "dir", "ffmpeg", "video_args", "audio_offset_ms"}
                string recordAction = GetString(a, "action", "");
                if (recordAction == "rebind_clock") {
                    int port = RebindRecordingClock(a);
                    IpcServer.Send(Reply.Ok(req.Id, w => w.WriteNumber("port", port)));
                    break;
                }
                if (!ClockServer.Connected) {
                    IpcServer.Send(Reply.Error(req.Id, "OBS plugin not connected to the clock port"));
                    break;
                }
                if (recordAction == "start") {
                    bool startNrt = GetString(a, "audio_source", "obs_mix") == "game_nrt";
                    bool startChapterOnly = GetBool(a, "chapter_only", false);
                    // Every check that can refuse a start runs before any recording
                    // state changes: a refused (e.g. duplicate) start must leave the
                    // recording that is still running exactly as it was.
                    if (startChapterOnly && !startNrt) throw new InvalidOperationException("Chapter recording requires game_nrt audio");
                    if (RecordingAudio.Enabled)
                        throw new InvalidOperationException("Recording audio is already running; stop the current recording first");
                    if (startNrt) {
                        using JsonDocument plugin = JsonDocument.Parse(ClockServer.PluginStatus ?? "{}");
                        if (!plugin.RootElement.TryGetProperty("audio_nrt", out JsonElement capability) || capability.ValueKind != JsonValueKind.True)
                            throw new InvalidOperationException("Update the OBS lockstep plugin for independent recording audio");
                        if (!plugin.RootElement.TryGetProperty("audio_tracks", out JsonElement tracks) || tracks.ValueKind != JsonValueKind.Number ||
                            tracks.GetInt32() != RecordingAudio.TrackCount)
                            throw new InvalidOperationException("Update the OBS lockstep plugin for two-track recording audio");
                        // Start cleans up after itself when it throws; nothing else changed yet.
                        RecordingAudio.Start(Audio.System, Path.Combine(Engine.ContentDirectory, "FMOD", "Desktop"), RuntimeModule.Settings.ClockPort);
                    }
                    RecordOnlyChapters = startChapterOnly;
                    recordingNrt = startNrt;
                    RecordingChapterActive = SceneControl.ChapterScene(Engine.Scene) ||
                        GetBool(a, "chapter_context", false) && Engine.Scene is LevelLoader or LevelExit or OverworldLoader;
                    recordingHasFrame = false; recordingSid = recordingSide = null; recordingSidLookupFailed = false;
                    recordingAudioFailure = null;
                    captureEpoch = new();
                    CaptureWait.Reset();
                    captureWaitExpired = false;
                    captureStarted = true;
                    recordingCaptureDirectory = GetString(a, "dir", "");
                }
                DrawFrameMarker = GetBool(a, "marker", DrawFrameMarker);
                continuousMusic = GetBool(a, "continuous_music", continuousMusic);
                if (recordAction == "stop") {
                    captureStarted = false;
                    captureEpoch = new();
                    RecordingAudio.Stop();
                }
                ClockServer.Send("R " + a.GetRawText());
                IpcServer.Send(Reply.Ok(req.Id, w => w.WriteBoolean("marker", DrawFrameMarker)));
                break;

            case "activate":
                if (a.TryGetProperty("map_task", out var taskAdmission)) MapTaskBoundary.Bind(taskAdmission);
                SceneControl.FreezeChapterSelect = GetBool(a, "freeze_chapter_select", SceneControl.FreezeChapterSelect);
                SceneControl.FreezeFileSelect = GetBool(a, "freeze_file_select", SceneControl.FreezeFileSelect);
                SceneControl.FreezeMainMenu = GetBool(a, "freeze_main_menu", SceneControl.FreezeMainMenu);
                continuousMusic = GetBool(a, "continuous_music", continuousMusic);
                if (!Active) {
                    Active = true;
                    SyncInputOwnership();
                    engineHalted = true;
                    Log.Info("bridge activated");
                }
                SendObservation(req.Id, a, defaultImage: false);
                break;

            case "map_task_admission":
                if (!Active || job != null) throw new InvalidOperationException("map task admission requires an idle active bridge");
                MapTaskBoundary.Bind(a);
                if (a.TryGetProperty("watermark", out var watermark))
                    MapTaskBoundary.Acknowledge(GetString(a, "epoch", ""), watermark.GetInt64());
                if (GetBool(a, "verify_context", false)) SendObservation(req.Id, a, defaultImage: false);
                else IpcServer.Send(Reply.Ok(req.Id));
                break;

            case "deactivate":
                Deactivate();
                IpcServer.Send(Reply.Ok(req.Id));
                break;

            case "create_save":
                if (job != null || Playback.Running) throw new InvalidOperationException("game action already running");
                string requestedName = GetString(a, "name", "").Trim();
                bool dryRun = GetBool(a, "dry_run", false);
                int createdSlot = SaveCreation.Start(requestedName, dryRun);
                IpcServer.Send(Reply.Ok(req.Id, w => {
                    w.WriteNumber("slot", createdSlot);
                    w.WriteString("name", requestedName);
                    w.WriteBoolean("started", !dryRun);
                    w.WriteBoolean("dry_run", dryRun);
                    w.WriteBoolean("persisted", File.Exists(UserIO.GetSaveFilePath(SaveData.GetFilename(createdSlot))));
                }));
                break;

            case "observe":
                SendObservation(req.Id, a, defaultImage: true);
                break;

            case "step":
                StartStep(req.Id, a);
                break;

            case "playback":
                // 规划回放：游戏不推进，按主控给的路线重画若干帧，画完再回复（见 Playback）
                if (!Active || job != null || Engine.Scene is not Level pbLevel) {
                    IpcServer.Send(Reply.Error(req.Id, "playback needs an active bridge, a level and no running step"));
                    break;
                }
                if (pbLevel.Transitioning) {
                    // 换房间的转场还没结束（不应出现：只在 Madeline 可操作时回放）：这次不画
                    IpcServer.Send(Reply.Ok(req.Id, w => { w.WriteNumber("frames", 0); w.WriteString("skipped", "transition"); }));
                    break;
                }
                if (Playback.Start(req.Id, a, pbLevel) is { } pbError) {
                    IpcServer.Send(Reply.Error(req.Id, pbError));
                }
                break;

            case "playback_clear":
                Playback.EndOverlay();
                IpcServer.Send(Reply.Ok(req.Id));
                break;

            case "cancel":
                reloadBoundaryHeld = false;
                if (job != null) {
                    job.Cancel();
                    FinishJob();
                }
                IpcServer.Send(Reply.Ok(req.Id));
                break;

            case "sim_assets":
                // 预置模拟器的资源表（贴图尺寸与精灵动画；只在本机使用，见 SimState.WriteAssets）
                byte[] assets = Reply.Object(SimState.WriteAssets);
                IpcServer.Send(Reply.Ok(req.Id, w => {
                    w.WritePropertyName("assets");
                    w.WriteRawValue(assets, skipInputValidation: true);
                }));
                break;
            case "sim_state":
                // 预置模拟器的起始状态：当前帧的完整场景（见 SimState）
                if (Engine.Scene is not Level simLevel) {
                    IpcServer.Send(Reply.Error(req.Id, "not in a level"));
                    break;
                }
                byte[] state = Reply.Object(w => SimState.Write(w, simLevel, GetInt(a, "margin", 4)));
                IpcServer.Send(Reply.Ok(req.Id, w => {
                    w.WritePropertyName("state");
                    w.WriteRawValue(state, skipInputValidation: true);
                }));
                break;

            case "teleport":
                // 仅供模拟器校准：在 test 存档里把 Madeline 放到指定位置附近的空位（不与实心物体重叠）
                Teleport(req.Id, a);
                break;

            case "load_room":
                // 仅供模拟器校准：在 test 存档里直接载入同一章节的某个房间（玩家重生在房间的出生点）
                LoadRoom(req.Id, a);
                break;

            case "speedrun_practice_room":
            case "speedrun_goto_room":
                GotoRoom(req.Id, a, querySupported: req.Cmd == "speedrun_goto_room");
                break;

            case "practice_savestate":
                PracticeSavestate(req.Id, a);
                break;

            case "console_command":
                // 游戏自己的控制台命令，只放行解锁关卡与心数（见 ConsoleCommands）；是否允许由主控按本次运行的许可决定
                ConsoleCommands.Run(req.Id, a);
                break;

            case "areas":
                // 官方章节（A 面）与各自的检查点：按段通关用（段 k = 检查点 k 到下一个检查点或章节结尾，0 是章节开头）
                IpcServer.Send(Reply.Ok(req.Id, WriteAreas));
                break;

            case "campaign_catalog":
                if (AreaData.Areas is not { Count: > 0 })
                    IpcServer.Send(Reply.Error(req.Id, "campaign catalog is not ready; wait for the game's content loader"));
                else
                    IpcServer.Send(Reply.Ok(req.Id, CampaignCatalog.Write));
                break;

            case "enter_checkpoint":
                // 按段通关：进入某个官方章节（A 面）的某个检查点，与在选章面板里选它相同；没到过的检查点也能进
                EnterCheckpoint(req.Id, a);
                break;

            case "skip_cutscene":
                // 仅供调试：直接调用跳过，不经过暂停菜单。主控与菜单宏改用暂停菜单跳过（与玩家操作一致）。
                bool skipped = false;
                if (Engine.Scene is Level level && level.InCutscene && !level.SkippingCutscene) {
                    level.SkipCutscene();
                    skipped = true;
                } else if (Engine.Scene is IntroVignette vignette && !vignette.exiting) {
                    // 序章开场的独立场景：等同于在它的暂停菜单里选"跳过"
                    vignette.StartGame();
                    skipped = true;
                }
                IpcServer.Send(Reply.Ok(req.Id, w => w.WriteBoolean("skipped", skipped)));
                break;

            default:
                IpcServer.Send(Reply.Error(req.Id, $"unknown cmd '{req.Cmd}'"));
                break;
        }
    }

    private static bool IsOfficial(AreaData? area) => area != null && (area.ToKey().SID ?? "").StartsWith("Celeste/")
        && area.Mode is { Length: > 0 } && area.Mode[0] != null;

    private static int RebindRecordingClock(JsonElement args) {
        int port = GetInt(args, "clock_port", 0);
        int current = RuntimeModule.Settings.ClockPort;
        if (port < 1024 || port > 65535 || port == RuntimeModule.Settings.Port)
            throw new ArgumentException("choose a separate local recording clock port");
        if (!File.Exists(Path.Combine(Everest.PathGame, "celeste-ai-instance.json")) ||
            !Active || !Frozen || !CanReload() || SaveData.Instance?.FileSlot != GetInt(args, "save_slot", -1))
            throw new InvalidOperationException("clock maintenance needs a frozen, isolated game on the expected save");
        string closedCapture = GetString(args, "closed_capture", "");
        // A stop request can lose its acknowledgement. Keep the requested
        // directory until a later start replaces it, even after audio stops.
        RecordingClockMaintenance.RequireCapture(recordingCaptureDirectory, closedCapture);
        if (port == current) {
            RecordingClockMaintenance.RequireOwnListener(current);
            return current;
        }
        if (GetInt(args, "previous_port", 0) != current)
            throw new InvalidOperationException("the previous recording clock port differs");
        RecordingClockMaintenance.Rebind(current, port, closedCapture);
        RuntimeModule.Settings.ClockPort = port;
        // The old independent-audio writer uses the old port's shared-memory mapping.
        // Recording recovery will open fresh streams after the dedicated OBS connects.
        RecordingAudio.Stop();
        captureStarted = false;
        captureEpoch = new();
        return port;
    }

    internal static string CleanName(string? key, Language? language = null) =>
        string.IsNullOrEmpty(key) ? "" : Dialog.Has(key, language) ? Dialog.Clean(key, language) : key;

    private static void WriteAreas(Utf8JsonWriter w) {
        Dialog.Languages.TryGetValue("english", out Language? english);
        Dialog.Languages.TryGetValue("schinese", out Language? chinese);
        void Names(string? key) {
            w.WriteString("name", CleanName(key));
            if (english != null) w.WriteString("name_en", CleanName(key, english));
            if (chinese != null) w.WriteString("name_zh", CleanName(key, chinese));
        }
        w.WriteStartArray("areas");
        foreach (AreaData area in AreaData.Areas) {
            if (!IsOfficial(area)) continue;
            ModeProperties mode = area.Mode[0];
            w.WriteStartObject();
            w.WriteNumber("id", area.ID);
            AreaKey key = area.ToKey();
            w.WriteString("sid", key.SID);
            int chapterNumber = key.ChapterIndex; // 同原生选章面板，插曲没有章节编号。
            if (chapterNumber > 0) w.WriteNumber("chapter_number", chapterNumber);
            else if (area.Interlude) w.WriteNull("chapter_number");
            Names(area.Name);
            w.WriteStartArray("checkpoints");
            WriteCheckpoints(w, mode, Names);
            w.WriteEndArray();
            w.WriteEndObject();
        }
        w.WriteEndArray();
    }

    internal static void WriteCheckpoints(Utf8JsonWriter w, ModeProperties mode, Action<string?> names) {
        w.WriteStartObject();
        w.WriteNumber("index", 0);
        w.WriteString("level", mode.MapData?.StartLevel()?.Name ?? "");
        names("overworld_start");
        w.WriteEndObject();
        CheckpointData[] checkpoints = mode.Checkpoints ?? Array.Empty<CheckpointData>();
        for (int i = 0; i < checkpoints.Length; i++) {
            w.WriteStartObject();
            w.WriteNumber("index", i + 1);
            w.WriteString("level", checkpoints[i].Level);
            names(checkpoints[i].Name);
            w.WriteEndObject();
        }
    }

    private static void EnterCheckpoint(long id, JsonElement a) {
        if (!Active) {
            IpcServer.Send(Reply.Error(id, "bridge not active; send activate first"));
            return;
        }
        if (job != null || Playback.Running) {
            IpcServer.Send(Reply.Error(id, "enter_checkpoint needs no running step or playback"));
            return;
        }
        if (SaveData.Instance == null || Engine.Scene is not (Level or Overworld)) {
            IpcServer.Send(Reply.Error(id, $"enter_checkpoint needs a loaded save in a level or on the map (scene={Engine.Scene?.GetType().Name ?? "none"})"));
            return;
        }
        int chapter = GetInt(a, "chapter", -1);
        int index = GetInt(a, "checkpoint", 0);
        AreaData? area = chapter >= 0 && chapter < AreaData.Areas.Count ? AreaData.Areas[chapter] : null;
        if (!IsOfficial(area)) {
            IpcServer.Send(Reply.Error(id, $"no official chapter {chapter}"));
            return;
        }
        CheckpointData[] checkpoints = area!.Mode[0].Checkpoints ?? Array.Empty<CheckpointData>();
        if (index < 0 || index > checkpoints.Length) {
            IpcServer.Send(Reply.Error(id, $"chapter {chapter} has checkpoints 0..{checkpoints.Length}"));
            return;
        }
        var key = new AreaKey(chapter, AreaMode.Normal);
        // 与选章面板相同：新会话从检查点开始（检查点的能力、标记由 Session 按检查点设置），经 LevelEnter 进入
        var session = new Session(key, index == 0 ? null : checkpoints[index - 1].Level);
        SaveData.Instance.LastArea = key;
        LevelEnter.Go(session, false);
        IpcServer.Send(Reply.Ok(id, w => {
            w.WriteNumber("chapter", chapter);
            w.WriteNumber("checkpoint", index);
            w.WriteString("room", session.Level);
        }));
    }

    private static void LoadRoom(long id, JsonElement a) {
        if (!Active) {
            IpcServer.Send(Reply.Error(id, "bridge not active; send activate first"));
            return;
        }
        if (SaveData.Instance?.Name != "test") {
            IpcServer.Send(Reply.Error(id, "load_room is only allowed on the 'test' save"));
            return;
        }
        if (Engine.Scene is not Level level || job != null || Playback.Running) {
            IpcServer.Send(Reply.Error(id, "load_room needs a level scene and no running step"));
            return;
        }
        string room = GetString(a, "room", "");
        // 旧请求指定 chapter 时仍默认 A；显式 mode 可选 0=A、1=B、2=C。
        AreaKey area;
        try {
            area = RoomAreaSelection.Select(level.Session.Area,
                a.TryGetProperty("chapter", out JsonElement ch) ? ch.GetInt32() : null,
                a.TryGetProperty("mode", out JsonElement md) ? md.GetInt32() : null);
        } catch (ArgumentException e) {
            IpcServer.Send(Reply.Error(id, e.Message));
            return;
        }
        MapData? map = area.ID < AreaData.Areas.Count ? AreaData.Get(area)?.Mode[(int) area.Mode]?.MapData : null;
        if (map == null || map.Get(room) == null) {
            IpcServer.Send(Reply.Error(id, $"no room '{room}' in chapter {area.ID}"));
            return;
        }
        var session = new Session(area) {
            Level = room,
            FirstLevel = false,
            StartedFromBeginning = false,
        };
        session.Inventory = area.Equals(level.Session.Area) ? level.Session.Inventory : AreaData.Get(area).Mode[(int) area.Mode].Inventory;
        // 校准用：可以预先设定会话标记（例如 2A 的追逐要求先经过房间 3）与能力（梦境冲刺、冲刺次数）
        if (a.TryGetProperty("levelFlags", out JsonElement lf) && lf.ValueKind == JsonValueKind.Array) {
            foreach (JsonElement f in lf.EnumerateArray()) session.LevelFlags.Add(f.GetString() ?? "");
        }
        if (a.TryGetProperty("flags", out JsonElement fl) && fl.ValueKind == JsonValueKind.Array) {
            foreach (JsonElement f in fl.EnumerateArray()) session.SetFlag(f.GetString() ?? "");
        }
        if (a.TryGetProperty("dreamDash", out JsonElement dd) && dd.ValueKind is JsonValueKind.True or JsonValueKind.False) {
            session.Inventory.DreamDash = dd.GetBoolean();
        }
        if (a.TryGetProperty("dashes", out JsonElement da) && da.ValueKind == JsonValueKind.Number) {
            session.Inventory.Dashes = da.GetInt32();
        }
        Vector2? spawn = null;
        if (a.TryGetProperty("spawn", out JsonElement sp) && sp.ValueKind == JsonValueKind.Array && sp.GetArrayLength() == 2) {
            spawn = new Vector2(sp[0].GetSingle(), sp[1].GetSingle());
        }
        Engine.Scene = new LevelLoader(session, spawn);
        IpcServer.Send(Reply.Ok(id, w => {
            w.WriteString("room", room);
            w.WriteNumber("chapter", area.ID);
            w.WriteNumber("mode", (int)area.Mode);
        }));
    }

    private static void GotoRoom(long id, JsonElement args, bool querySupported) {
        if (!Active || job != null || Playback.Running || Engine.Scene is not Level level || level.Completed) {
            IpcServer.Send(Reply.Error(id, "practice requires an active, unfinished level with no step or playback"));
            return;
        }
        Session current = level.Session;
        AreaKey area = current.Area;
        if (!IsOfficial(AreaData.Get(area)) || SaveData.Instance?.FileSlot != GetInt(args, "slot", -1) ||
            area.SID != GetString(args, "sid", "") || (int)area.Mode != GetInt(args, "mode", -1)) {
            IpcServer.Send(Reply.Error(id, "practice target does not match the current official chapter, side and save"));
            return;
        }
        if (querySupported && !args.TryGetProperty("room", out _)) {
            IpcServer.Send(Reply.Ok(id, w => {
                w.WriteStartArray("rooms");
                foreach (LevelData candidate in current.MapData.Levels) {
                    if (candidate.Spawns.Count == 0) continue;
                    w.WriteStartObject();
                    w.WriteString("room", candidate.Name);
                    w.WriteStartArray("spawns");
                    foreach (Vector2 position in candidate.Spawns) WriteSpawn(w, position);
                    w.WriteEndArray();
                    w.WriteEndObject();
                }
                w.WriteEndArray();
            }));
            return;
        }
        string room = GetString(args, "room", "");
        if (room.Length == 0 || current.MapData.Get(room) is not { Spawns.Count: > 0 } destination) {
            IpcServer.Send(Reply.Error(id, "practice room does not exist or has no spawn"));
            return;
        }
        Vector2? respawn = null;
        if (args.TryGetProperty("spawn_index", out JsonElement index)) {
            if (index.ValueKind != JsonValueKind.Number || !index.TryGetInt32(out int spawn) ||
                spawn < 0 || spawn >= destination.Spawns.Count) {
                IpcServer.Send(Reply.Error(id, $"spawn_index must be from 0 to {destination.Spawns.Count - 1}"));
                return;
            }
            respawn = destination.Spawns[spawn];
        }
        // Keep StartCheckpoint null so the original Restart Chapter menu returns to the chapter start.
        var practice = new Session(area) {
            Level = room,
            FirstLevel = false,
            StartedFromBeginning = false,
            Inventory = current.Inventory,
            Dreaming = current.Dreaming,
            CoreMode = current.CoreMode,
            RespawnPoint = respawn,
        };
        Engine.Scene = new LevelLoader(practice);
        IpcServer.Send(Reply.Ok(id, w => {
            w.WriteString("room", room);
            if (respawn is { } position) {
                w.WritePropertyName("spawn");
                WriteSpawn(w, position);
            }
        }));
    }

    private static void WriteSpawn(Utf8JsonWriter w, Vector2 position) {
        w.WriteStartArray();
        w.WriteNumberValue(position.X);
        w.WriteNumberValue(position.Y);
        w.WriteEndArray();
    }

    private static void PracticeSavestate(long id, JsonElement args) {
        if (!PracticeSaves.Available)
            throw new InvalidOperationException("practice savestates require Speedrun Tool 3.29.2 or compatible exports");
        string action = GetString(args, "action", "");
        if (action == "status") {
            IpcServer.Send(Reply.Ok(id, w => {
                w.WriteStartArray("slots");
                for (int i = 1; i <= 2; i++) {
                    w.WriteStartObject();
                    w.WriteNumber("slot", i);
                    if (PracticeSaves.Get(i) is { } saved) {
                        w.WriteString("map", saved.Sid);
                        w.WriteNumber("mode", (int)saved.Side);
                        w.WriteString("room", saved.Room);
                    }
                    w.WriteEndObject();
                }
                w.WriteEndArray();
            }));
            return;
        }
        int slot = GetInt(args, "slot", 0);
        if (slot is < 1 or > 2 || action is not ("save" or "load"))
            throw new ArgumentException("choose save/load and practice slot 1 or 2");
        if (captureStarted || RecordingAudio.Enabled || ClockServer.LockstepRequested)
            throw new InvalidOperationException("practice savestates are unavailable during recording");
        if (!Active || job != null || Playback.Running || Engine.Scene is not Level level || level.Completed ||
            UserIO.Saving || !IsOfficial(AreaData.Get(level.Session.Area)) ||
            SaveData.Instance?.FileSlot != GetInt(args, "file_slot", -1) ||
            level.Session.Area.SID != GetString(args, "sid", "") ||
            (int)level.Session.Area.Mode != GetInt(args, "mode", -1))
            throw new InvalidOperationException("practice savestates require the active target level, side and save");
        if (action == "save") {
            Player? player = StateExtractor.GetPlayer(level);
            if (player == null || !StateExtractor.IsControllable(level, player) || level.Transitioning || level.Wipe != null)
                throw new InvalidOperationException("wait for a stable, controllable frame to save");
            PracticeSaves.Save(slot, level, player, CurrentInput);
        } else {
            var restored = PracticeSaves.Restore(slot, level);
            CurrentInput = restored.Input;
            Playback.EndOverlay();
        }
        SendObservation(id, args, defaultImage: false);
    }

    private static void Teleport(long id, JsonElement a) {
        if (!Active || job != null) {
            IpcServer.Send(Reply.Error(id, "teleport needs an active bridge and no running step"));
            return;
        }
        if (SaveData.Instance?.Name != "test") {
            IpcServer.Send(Reply.Error(id, "teleport is only allowed on the 'test' save"));
            return;
        }
        if (Engine.Scene is not Level level || level.Tracker.GetEntity<Player>() is not { } player) {
            IpcServer.Send(Reply.Error(id, "no player"));
            return;
        }
        if (!a.TryGetProperty("x", out JsonElement xe) || !a.TryGetProperty("y", out JsonElement ye)) {
            IpcServer.Send(Reply.Error(id, "missing x/y"));
            return;
        }
        var target = new Vector2(MathF.Round(xe.GetSingle()), MathF.Round(ye.GetSingle()));
        Vector2 original = player.Position;
        Vector2? found = null;
        // 由近到远找一个不与实心物体重叠、且在房间内的位置
        for (int r = 0; r <= 48 && found == null; r++) {
            for (int dy = -r; dy <= r && found == null; dy++) {
                for (int dx = -r; dx <= r && found == null; dx++) {
                    if (Math.Max(Math.Abs(dx), Math.Abs(dy)) != r) continue;
                    Vector2 p = target + new Vector2(dx, dy);
                    player.Position = p;
                    if (!player.CollideCheck<Solid>() && level.Bounds.Contains((int) p.X, (int) p.Y - 6)) found = p;
                }
            }
        }
        if (found == null) {
            player.Position = original;
            IpcServer.Send(Reply.Error(id, "no free spot near target"));
            return;
        }
        player.Position = found.Value;
        player.ZeroRemainderX();
        player.ZeroRemainderY();
        player.Speed = Vector2.Zero;
        player.Dashes = player.MaxDashes;
        if (player.StateMachine.State != Player.StNormal) player.StateMachine.State = Player.StNormal;
        IpcServer.Send(Reply.Ok(id, w => {
            w.WriteNumber("x", found.Value.X);
            w.WriteNumber("y", found.Value.Y);
        }));
    }

    private static void SendObservation(long id, JsonElement a, bool defaultImage, bool allowDefer = true) {
        bool image = GetBool(a, "image", defaultImage);
        if (image && allowDefer && TickMayAdvance) {
            // The rest of this tick advances a frame (idle menu/loader or a
            // running step), which would invalidate an image of the current one.
            // Observe that frame instead, right before its own draw.
            DeferredObservations.Add(new DeferredObservation(id, a, defaultImage));
            return;
        }
        SnapshotOptions opt = ReadSnapshotOptions(a);
        string buffer = GetString(a, "buffer", "level");
        string held = PracticeSaves.HeldKeys(CurrentInput);
        string inputFormat = CurrentInput.Tas ? "celeste_tas" : "celeste_ai";
        byte[] obs = Reply.Object(w => StateExtractor.WriteSnapshot(w, opt));
        void Body(Utf8JsonWriter w) {
            w.WriteBoolean("active", Active);
                    w.WriteBoolean("frozen", Frozen);
                    w.WriteBoolean("input_owned", OwnsInput);
                    w.WriteString("freeze_scope", "configured-menus");
            w.WriteString("held_keys", held);
            w.WriteString("input_format", inputFormat);
            w.WritePropertyName("obs");
            w.WriteRawValue(obs, skipInputValidation: true);
        }
        if (image) {
            PendingRenders.Add(new RenderReply(id, Body, buffer, Engine.Scene, Frame, StoryText.VisibleStoryHud(Engine.Scene)));
        } else {
            IpcServer.Send(Reply.Ok(id, Body));
        }
    }

    private static void StartStep(long id, JsonElement a) {
        if (!Active) {
            IpcServer.Send(Reply.Error(id, "bridge not active; send activate first"));
            return;
        }
        if (job != null || Playback.Running) {
            IpcServer.Send(Reply.Error(id, "busy: a step or a playback is already running"));
            return;
        }
        if (MapTaskBoundary.OutsideCurrentLevel()) {
            IpcServer.Send(Reply.Error(id, "Current Level is outside the map task scope; no input sent"));
            return;
        }
        if (!a.TryGetProperty("inputs", out JsonElement inputs)) {
            IpcServer.Send(Reply.Error(id, "missing 'inputs'"));
            return;
        }

        string inputFormat = GetString(a, "input_format", "celeste_ai");
        List<InputFrame> plan = StepJob.ParsePlan(inputs, MaxPlanFrames, inputFormat);
        InputFrame.ValidateTransition(CurrentInput, inputFormat == "celeste_tas");
        List<StepJob.ExpectRow?>? expect = StepJob.ParseExpect(a, MaxPlanFrames);
        float tolerance = a.TryGetProperty("tolerance", out JsonElement tol) && tol.ValueKind == JsonValueKind.Number
            ? Math.Max(0f, tol.GetSingle()) : 1f;
        List<string> stopOn = a.TryGetProperty("stop_on", out JsonElement s) && s.ValueKind == JsonValueKind.Array
            ? s.EnumerateArray().Select(e => e.GetString() ?? "").Where(x => x.Length > 0).ToList()
            : new List<string>();
        // 按段通关：进入这些房间（这一截终点检查点的房间）时停下，停止原因记为 room；其他换房间不受影响
        List<string> stopRooms = a.TryGetProperty("stop_rooms", out JsonElement sr) && sr.ValueKind == JsonValueKind.Array
            ? sr.EnumerateArray().Select(e => e.GetString() ?? "").Where(x => x.Length > 0).ToList()
            : new List<string>();

        ActionPolicy policy = ActionPolicy.Read(a);
        Playback.EndOverlay(); // 校验通过后才清理规划回放
        job = new StepJob(
            id, plan, stopOn,
            framesPerTick: GetInt(a, "speed", 1),
            wantImage: GetBool(a, "image", true),
            buffer: GetString(a, "buffer", "level"),
            snapshot: ReadSnapshotOptions(a),
            recordTrajectory: GetBool(a, "trajectory", true),
            recordEntities: GetBool(a, "entityTrajectory", false),
            expect: expect,
            tolerance: tolerance,
            progressEvery: GetInt(a, "progress", 0),
            stopRooms: stopRooms, inputFormat: inputFormat, actionPolicy: policy,
            nativeAreaEntry: GetBool(a, "native_area_entry", false));

        if (job.Finished) {
            FinishJob(); // 空计划：直接回报当前帧
        }
    }

    private static SnapshotOptions ReadSnapshotOptions(JsonElement a) => new() {
        Entities = GetBool(a, "entities", true),
        Tiles = GetBool(a, "tiles", true),
        Margin = GetInt(a, "margin", 16),
        Room = GetString(a, "scope", "view") == "room",
        Fields = GetBool(a, "fields", false),
    };

    private static bool IsJson(string text) {
        try {
            using JsonDocument _ = JsonDocument.Parse(text);
            return true;
        } catch (JsonException) {
            return false;
        }
    }

    private static bool GetBool(JsonElement a, string name, bool fallback) =>
        a.ValueKind == JsonValueKind.Object && a.TryGetProperty(name, out JsonElement v) && v.ValueKind is JsonValueKind.True or JsonValueKind.False
            ? v.GetBoolean() : fallback;

    private static int GetInt(JsonElement a, string name, int fallback) =>
        a.ValueKind == JsonValueKind.Object && a.TryGetProperty(name, out JsonElement v) && v.ValueKind == JsonValueKind.Number
            ? v.GetInt32() : fallback;

    private static string GetString(JsonElement a, string name, string fallback) =>
        a.ValueKind == JsonValueKind.Object && a.TryGetProperty(name, out JsonElement v) && v.ValueKind == JsonValueKind.String
            ? v.GetString() ?? fallback : fallback;
}
