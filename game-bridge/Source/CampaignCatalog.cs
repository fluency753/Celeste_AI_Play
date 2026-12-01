using System;
using System.Linq;
using System.Reflection;
using System.Text.Json;
using Celeste;
using Celeste.Mod;
using MonoMod.ModInterop;

namespace CelesteAI.Bridge;

internal static class CampaignCatalog {
    public const int Format = 1;

    public static void Write(Utf8JsonWriter writer) {
        // Bind the optional published exports locally. MonoMod's global import
        // registry would retain the Bridge type after a hot reload.
        var helper = Everest.Modules.FirstOrDefault(module => module.Metadata.Name == "CollabUtils2");
        Type? exports = helper?.GetType().Assembly.GetType("Celeste.Mod.CollabUtils2.LobbyHelper+ModExports");
        if (exports?.GetCustomAttribute<ModExportNameAttribute>()?.Name != "CollabUtils2.LobbyHelper")
            exports = null;
        T? Export<T>(string name) where T : Delegate {
            var method = exports?.GetMethod(name, BindingFlags.Public | BindingFlags.Static,
                null, new[] { typeof(string) }, null);
            return method == null ? null : Delegate.CreateDelegate(typeof(T), method, throwOnBindFailure: false) as T;
        }
        var collabFor = Export<Func<string, string?>>("GetCollabNameForSID");
        var isCollabLobby = Export<Func<string, bool>>("IsCollabLobby");
        var lobbyForMap = Export<Func<string, string?>>("GetLobbyForMap");
        var lobbyForGym = Export<Func<string, string?>>("GetLobbyForGym");
        var isHeartSide = Export<Func<string, bool>>("IsHeartSide");
        Dialog.Languages.TryGetValue("schinese", out Language? chinese);
        writer.WriteNumber("catalog_version", Format);
        writer.WriteStartArray("maps");
        foreach (AreaData area in AreaData.Areas) {
            if (string.IsNullOrEmpty(area.SID) || area.Mode == null) continue;
            string sid = area.SID;
            string? collab = collabFor?.Invoke(sid);
            string? gymLobby = lobbyForGym?.Invoke(sid);
            string? mapLobby = lobbyForMap?.Invoke(sid);
            bool isLobby = isCollabLobby?.Invoke(sid) == true;
            string? lobby = isLobby ? sid : gymLobby ?? mapLobby;
            string? role = isLobby ? "lobby" : gymLobby != null ? "gym" : mapLobby != null
                ? (isHeartSide?.Invoke(sid) == true ? "heart_side" : "member") : null;
            for (int nativeMode = 0; nativeMode < area.Mode.Length; nativeMode++) {
                if (!area.HasMode((AreaMode)nativeMode)) continue;
                ModeProperties mode = area.Mode[nativeMode];
                writer.WriteStartObject();
                writer.WriteString("sid", sid);
                writer.WriteNumber("mode", nativeMode);
                writer.WriteString("level_set", area.LevelSet);
                writer.WriteString("name", Bridge.CleanName(area.Name));
                if (chinese != null) writer.WriteString("name_zh", Bridge.CleanName(area.Name, chinese));
                writer.WriteString("collab", collab);
                writer.WriteString("lobby_sid", lobby);
                writer.WriteString("lobby_role", role);
                writer.WriteStartArray("checkpoints");
                Bridge.WriteCheckpoints(writer, mode, key => writer.WriteString("name", Bridge.CleanName(key)));
                writer.WriteEndArray();
                writer.WriteEndObject();
            }
        }
        writer.WriteEndArray();
    }
}
