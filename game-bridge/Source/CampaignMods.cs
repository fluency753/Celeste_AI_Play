using System;
using System.Collections;
using System.Collections.Generic;
using System.Linq;
using System.Reflection;
using Celeste;
using Celeste.Mod;
using Celeste.Mod.Entities;
using Monocle;

namespace CelesteAI.Bridge;

internal static class CampaignMods {
    private const BindingFlags PublicInstance = BindingFlags.Instance | BindingFlags.Public;
    private const BindingFlags InstanceFields = PublicInstance | BindingFlags.NonPublic;
    private const string LobbyHelper = "Celeste.Mod.CollabUtils2.UI.ReturnToLobbyHelper";
    internal const string PauseHintMenuId = "strawberryjam2021_menu_hint";

    internal static EverestModule? Loaded(string name) =>
        Everest.Modules.FirstOrDefault(module => module.Metadata.Name == name);

    private static Type? HintControllerType() {
        var mod = Loaded("StrawberryJam2021");
        // This release's callback closes the native pause menu then shows a Textbox in the same Level.
        return mod?.Metadata.Version.ToString() == "1.0.13"
            ? mod.GetType().Assembly.GetType("Celeste.Mod.StrawberryJam2021.Entities.HintController") : null;
    }

    internal static bool IsPauseHintItem(TextMenu.Item item) {
        if (Engine.Scene is not Level { Paused: true, PauseMainMenuOpen: true } level ||
                item.GetType() != typeof(TextMenu.Button) || item.Container is not { } menu || menu.Scene != level ||
                level.Entities.toRemove.Contains(menu) || item.OnPressed is not { } callback ||
                callback.GetInvocationList().Length != 1 || callback.Method.Name != "<Level_OnCreatePauseMenuButtons>b__1" ||
                callback.Method.DeclaringType is not { } closure || HintControllerType() is not { } controllerType ||
                closure.DeclaringType != controllerType || callback.Target is not { } target) return false;
        return ReferenceEquals(closure.GetField("menu", InstanceFields)?.GetValue(target), menu) &&
            closure.GetField("hintController", InstanceFields)?.GetValue(target) is Entity controller &&
            controller.GetType() == controllerType && controller.Scene == level && !level.Entities.toRemove.Contains(controller) &&
            HasNativePauseCancel(level, menu);
    }

    private static bool HasNativePauseCancel(Level level, TextMenu menu) {
        // Shown by the SJ callback before it starts dialogue. Standard Everest
        // 6642 appends its Unpause event to the original Level menu cancel.
        if (menu.OnCancel?.GetInvocationList() is not { Length: 1 or 2 } calls) return false;
        var cancel = calls[0];
        if (cancel.Method.Name != "<Pause>b__3" || cancel.Method.DeclaringType is not { } owner ||
                owner.DeclaringType != typeof(Level) || cancel.Target is not { } target ||
                !ReferenceEquals(owner.GetField("<>4__this", InstanceFields)?.GetValue(target), level) ||
                !ReferenceEquals(owner.GetField("menu", InstanceFields)?.GetValue(target), menu)) return false;
        return calls.Length == 1 || (calls[1].Method.DeclaringType == typeof(Level) &&
            calls[1].Method.Name.StartsWith("<Pause>g__Unpause|", StringComparison.Ordinal) && ReferenceEquals(calls[1].Target, level));
    }

    internal static bool TryGetPauseHint(Level level, out Textbox? box) {
        box = null;
        if (!level.Paused || level.Frozen || level.PauseMainMenuOpen || level.SkippingCutscene || level.RetryPlayerCorpse != null ||
                HintControllerType() is not { } controllerType || StoryText.SceneEntity<TextMenu>(level) != null) return false;

        foreach (var controller in StoryText.SceneEntities<Entity>(level)) {
            if (controller.GetType() != controllerType || !controller.Active || controller.Components == null) continue;
            foreach (var component in controller.Components) {
                if (component is not Coroutine routine) continue;
                foreach (var iterator in StoryPlayback.RoutineChain(routine)) {
                    if (!StoryText.IsRoutine(iterator, controllerType, "ShowHintSequence") ||
                            !ReferenceEquals(iterator.GetType().GetField("<>4__this", InstanceFields)?.GetValue(iterator), controller)) continue;
                    // The native Say iterator holds the exact Textbox created for this hint (Everest 6642).
                    if (iterator.Current is IEnumerator say && StoryText.IsRoutine(say, typeof(Textbox), "Say")) {
                        var fields = say.GetType().GetFields(InstanceFields).Where(field => field.FieldType == typeof(Textbox)).ToArray();
                        if (fields.Length == 1 && fields[0].GetValue(say) is Textbox current &&
                                current.Scene == level && !level.Entities.toRemove.Contains(current)) box = current;
                    }
                    return true;
                }
            }
        }
        return false;
    }

    // These Collab Utils 2 releases write completed stats for a Heart Side's lobby
    // when RegisterCompletion handles the Heart Side. Other versions may expose
    // grouping without this effect; an explicit proof remains available.
    // 1.13.7 only added per-side credits pages to the chapter panel. Before adding a
    // release, compare its assembly and run calibration/chapter_reset --collab on it.
    internal static bool KnownCollabRules(EverestModule? module) =>
        module?.Metadata.Version.ToString() is "1.13.6" or "1.13.7";

    // Collab Utils 2 hosts the lobby's chapter panel and journal inside a wrapped
    // Overworld in the current Level. No ModInterop export exposes it.
    private static SceneWrappingEntity? LobbyOverworld() {
        var mod = Loaded("CollabUtils2");
        return KnownCollabRules(mod)
            ? mod!.GetType().Assembly.GetType("Celeste.Mod.CollabUtils2.UI.InGameOverworldHelper")
                ?.GetField("overworldWrapper", BindingFlags.NonPublic | BindingFlags.Static)?.GetValue(null) as SceneWrappingEntity
            : null;
    }

    /// <summary>The lobby's chapter panel or journal holds the player. Opening sets StDummy one frame before the menu joins the Level.</summary>
    internal static bool LobbyMenuOpen(Level level) =>
        LobbyOverworld() is { } menu && (menu.Scene == level || level.Entities.toAdd.Contains(menu));

    internal static (Overworld World, OuiChapterPanel Panel)? InGameChapterPanel(Monocle.Scene? scene) =>
        scene is Level && LobbyOverworld() is { Initialized: true, WrappedScene: Overworld { Current: OuiChapterPanel panel } world } menu &&
            menu.Scene == scene ? (world, panel) : null;

    internal sealed record AltEntrance(string ParentSid, string Label);

    internal static Dictionary<string, AltEntrance> AltEntrances() {
        var result = new Dictionary<string, AltEntrance>(StringComparer.Ordinal);
        var method = Loaded("AltSidesHelper")?.GetType().GetMethod("GetMetaForAreaData",
            BindingFlags.Public | BindingFlags.Static, null, new[] { typeof(AreaData) }, null);
        if (method == null) return result;
        var sides = method.ReturnType.GetProperty("Sides", PublicInstance);
        var mode = sides?.PropertyType.GetElementType();
        var map = mode?.GetProperty("Map", PublicInstance);
        var label = mode?.GetProperty("Label", PublicInstance);
        var replaceA = mode?.GetProperty("OverrideVanillaSideData", PublicInstance);
        if (map?.PropertyType != typeof(string) || label?.PropertyType != typeof(string)
                || replaceA?.PropertyType != typeof(bool)) return result;
        var loaded = AreaData.Areas.Select(area => area.SID).ToHashSet(StringComparer.Ordinal);
        foreach (var area in AreaData.Areas) {
            var metadata = method.Invoke(null, new object[] { area });
            if (metadata == null || sides!.GetValue(metadata) is not Array entries) continue;
            foreach (var entry in entries) {
                if (entry == null) continue;
                var target = (bool)replaceA.GetValue(entry)! ? area.SID : map.GetValue(entry) as string;
                if (target != null && loaded.Contains(target) && label.GetValue(entry) is string key)
                    result.TryAdd(target, new(area.SID, key));
            }
        }
        return result;
    }

    internal static bool TryLobbyAction(TextMenu.Item item, out string? action, out AreaKey? target) {
        action = null;
        target = null;
        if (item is not TextMenu.Button || item.OnPressed?.GetInvocationList().Length != 1)
            return false;
        var callback = item.OnPressed;
        var mod = Loaded("CollabUtils2");
        if (!KnownCollabRules(mod) || callback.Method.DeclaringType is not { } owner ||
                owner.Assembly != mod!.GetType().Assembly || owner.DeclaringType?.FullName != LobbyHelper ||
                Monocle.Engine.Scene is not Level level ||
                !ReferenceEquals(owner.GetField("level")?.GetValue(callback.Target), level))
            return false;
        // Exact callback identities from the installed release, not menu text.
        // The confirmation's buttons are b__0 save, b__1 do not save and b__2 cancel;
        // b__3 and b__4 are the menu's own pause and back handlers, never an item.
        switch (callback.Method.Name) {
            case "<openReturnToLobbyConfirmMenu>b__2":
                return true;
            case "<onCreatePauseMenuButtons>b__1":
            case "<openReturnToLobbyConfirmMenu>b__1":
                action = "return_to_map";
                break;
            case "<openReturnToLobbyConfirmMenu>b__0":
                action = "save_quit";
                break;
            default:
                return false;
        }
        var session = mod.GetType().GetProperty("Session", PublicInstance)?.GetValue(mod);
        var sid = session?.GetType().GetProperty("LobbySID", PublicInstance)?.GetValue(session) as string;
        if (sid != null && AreaData.Get(sid) is { } lobby) target = lobby.ToKey();
        return true;
    }
}
