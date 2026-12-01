using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;
using Celeste;
using Celeste.Mod;

namespace CelesteAI.Bridge;

internal static class MapTaskBoundary {
    internal sealed record Identity(string Sid, int Mode);
    internal sealed record Route(Identity Source, Identity Target);
    internal sealed record Admission(string Owner, int Slot, Identity[] Maps, Route[]? Routes, Identity[]? Transit);
    internal sealed record Fact(long Sequence, string Kind, Identity Map, string Room, long Ticks);
    internal sealed record State(Admission? Policy, string? Epoch, long Sequence, Fact[] Facts, Identity? Blocked);
    private static readonly JsonSerializerOptions Json = new() { PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower };
    private static volatile Admission? policy;
    private static readonly object Sync = new();
    private static long sequence;
    private static string? epoch;
    public static long Cursor { get { lock (Sync) return sequence; } }
    private static readonly List<Fact> facts = new();
    private static Identity? blocked;
    private static Level? enteredLevel;
    private static string? observedRoom;
    private static Session? lastClear;
    private static Session? lastHeart;

    public static bool Bound => policy != null;
    public static void Load() {
        Everest.Events.Level.OnComplete += OnComplete;
        On.Celeste.SaveData.RegisterHeartGem += OnHeart;
    }

    public static void Unload() {
        Everest.Events.Level.OnComplete -= OnComplete;
        On.Celeste.SaveData.RegisterHeartGem -= OnHeart;
        Clear();
    }

    public static void Clear() {
        policy = null;
        epoch = null;
        lock (Sync) {
            facts.Clear();
            sequence = 0;
        }
        blocked = null;
        enteredLevel = null;
        observedRoom = null;
        lastClear = null;
        lastHeart = null;
    }

    public static void Bind(JsonElement value) {
        var next = value.Deserialize<Admission>(Json);
        if (next == null || string.IsNullOrWhiteSpace(next.Owner) || next.Slot < 0
                || next.Maps == null || next.Maps.Length == 0
                || next.Maps.Any(map => map == null || string.IsNullOrWhiteSpace(map.Sid) || map.Mode < 0))
            throw new InvalidOperationException("invalid map task admission");
        if (next.Owner != policy?.Owner) {
            Clear();
            epoch = Guid.NewGuid().ToString("N");
            enteredLevel = Monocle.Engine.Scene as Level;
            observedRoom = enteredLevel?.Session.Level;
        }
        else if (next.Slot != policy.Slot) throw new InvalidOperationException("map task save slot cannot change");
        policy = next;
    }

    public static bool AllowSlot(int? slot) => policy is not { } live || slot == live.Slot;

    public static bool AllowNativeRoute(AreaKey source, AreaKey target, int slot) =>
        policy is { } live && slot == live.Slot && live.Routes?.Contains(new Route(
            new Identity(source.SID, (int)source.Mode), new Identity(target.SID, (int)target.Mode))) == true;

    public static bool OutsideCurrentLevel() {
        if (policy is not { } live || Monocle.Engine.Scene is not Level level) return false;
        var area = level.Session.Area;
        var key = new Identity(area.SID, (int)area.Mode);
        return SaveData.Instance?.FileSlot != live.Slot ||
            !(live.Maps.Contains(key) || live.Transit?.Contains(key) == true ||
                (live.Routes?.Any(route => route.Target == key) == true &&
                    SummitEpilogue.IsNativeDestination(level.Session, live.Slot)));
    }

    public static bool Allow(AreaKey area, int? slot) {
        if (policy is not { } live) return true;
        var destination = new Identity(area.SID, (int)area.Mode);
        if (slot == live.Slot && Array.IndexOf(live.Maps, destination) >= 0) return true;
        blocked = destination;
        return false;
    }

    public static void SampleScene(Monocle.Scene scene) {
        if (policy == null) return;
        var level = scene as Level;
        if (level == null) {
            enteredLevel = null;
            observedRoom = null;
            return;
        }
        var room = level.Session.Level;
        if (!ReferenceEquals(level, enteredLevel)) {
            enteredLevel = level;
            lastClear = null;
            lastHeart = null;
            Capture("enter", level);
        } else if (room != observedRoom) {
            Capture("room", level);
        }
        observedRoom = room;
    }

    private static void OnHeart(On.Celeste.SaveData.orig_RegisterHeartGem orig, SaveData save, AreaKey area) {
        orig(save, area);
        if (policy == null || Monocle.Engine.Scene is not Level level ||
                level.Session.Area.SID != area.SID || level.Session.Area.Mode != area.Mode) return;
        SampleScene(level);
        if (ReferenceEquals(lastHeart, level.Session)) return;
        lastHeart = level.Session;
        Capture("heart", level);
    }

    private static void OnComplete(Level level) {
        if (policy == null) return;
        SampleScene(level);
        if (ReferenceEquals(lastClear, level.Session)) return;
        lastClear = level.Session;
        Capture("clear", level);
    }

    private static void Capture(string kind, Level level) {
        if (policy is not { } live || SaveData.Instance?.FileSlot != live.Slot) return;
        var session = level.Session;
        var map = new Identity(session.Area.SID, (int)session.Area.Mode);
        lock (Sync) facts.Add(new(++sequence, kind, map, session.Level, session.Time));
    }

    public static void Acknowledge(string? observedEpoch, long watermark) {
        if (observedEpoch != epoch) return;
        lock (Sync) facts.RemoveAll(fact => fact.Sequence <= watermark);
        blocked = null;
    }

    public static void Write(Utf8JsonWriter writer) {
        if (policy is not { } live) return;
        writer.WriteString("map_task_owner", live.Owner);
        writer.WriteString("map_task_epoch", epoch);
        writer.WritePropertyName("map_task_facts");
        lock (Sync) JsonSerializer.Serialize(writer, facts, Json);
        if (blocked != null) {
            writer.WritePropertyName("map_task_blocked");
            JsonSerializer.Serialize(writer, blocked, Json);
        }
    }

    public static State Export() {
        lock (Sync) return new(policy, epoch, sequence, facts.ToArray(), blocked);
    }

    public static void Restore(JsonElement value) {
        var state = value.Deserialize<State>();
        if (state == null) return;
        policy = state.Policy;
        epoch = state.Epoch;
        sequence = state.Sequence;
        facts.Clear();
        facts.AddRange(state.Facts);
        blocked = state.Blocked;
        enteredLevel = Monocle.Engine.Scene as Level;
        observedRoom = enteredLevel?.Session.Level;
        lastClear = enteredLevel is { Completed: true } ? enteredLevel.Session : null;
    }
}
