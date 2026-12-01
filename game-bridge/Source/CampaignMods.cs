using System;
using System.Collections.Generic;
using System.Linq;
using System.Reflection;
using Celeste;
using Celeste.Mod;
using Celeste.Mod.Entities;

namespace CelesteAI.Bridge;

internal static class CampaignMods {
    private const BindingFlags PublicInstance = BindingFlags.Instance | BindingFlags.Public;
    private const string LobbyHelper = "Celeste.Mod.CollabUtils2.UI.ReturnToLobbyHelper";

    internal static EverestModule? Loaded(string name) =>
        Everest.Modules.FirstOrDefault(module => module.Metadata.Name == name);

    // Collab Utils 2 1.13.6 writes completed stats for a Heart Side's lobby
    // when RegisterCompletion handles the Heart Side. Other versions may expose
    // grouping without this effect; an explicit proof remains available.
    internal static bool KnownCollabRules(EverestModule? module) =>
        module?.Metadata.Version.ToString() == "1.13.6";

    internal static (Overworld World, OuiChapterPanel Panel)? InGameChapterPanel(Monocle.Scene? scene) {
        if (scene is not Level) return null;
        var mod = Loaded("CollabUtils2");
        if (!KnownCollabRules(mod)) return null;
        // Collab Utils 2 hosts the chapter panel inside a wrapped Overworld in
        // the current Level. No ModInterop export exposes its visible selection.
        var helper = mod!.GetType().Assembly.GetType("Celeste.Mod.CollabUtils2.UI.InGameOverworldHelper");
        const BindingFlags PrivateStatic = BindingFlags.NonPublic | BindingFlags.Static;
        if (helper?.GetField("overworldWrapper", PrivateStatic)?.GetValue(null) is not SceneWrappingEntity wrapper ||
                !wrapper.Initialized || wrapper.Scene != scene || wrapper.WrappedScene is not Overworld world ||
                world.Current is not OuiChapterPanel panel)
            return null;
        return (world, panel);
    }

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
        switch (callback.Method.Name) {
            case "<openReturnToLobbyConfirmMenu>b__4":
                return true;
            case "<onCreatePauseMenuButtons>b__1":
            case "<openReturnToLobbyConfirmMenu>b__3":
                action = "return_to_map";
                break;
            case "<openReturnToLobbyConfirmMenu>b__2":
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
