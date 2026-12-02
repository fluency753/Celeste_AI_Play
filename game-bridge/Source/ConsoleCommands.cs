using System;
using System.Linq;
using System.Text.Json;
using Celeste;
using Monocle;

namespace CelesteAI.Bridge;

/// <summary>
/// 游戏自己的控制台命令，只放行解锁关卡与心数两条（1.29.0）：<c>cheat</c> 切换当前存档的作弊模式（游戏载入存档时按它
/// 解锁全部章节与 B／C 面），<c>hearts [数量]</c> 把当前地图集的水晶之心设为该数量（不写数量即全部）。
/// 由主控按本次运行的许可调用；其余命令一律拒绝，参数也只接受这两条命令原生的写法。
/// 游戏只在启动后第一次载入存档时按作弊模式解锁章节（SaveData.AfterInitialize：作弊模式下解锁章节数设为本地图集的最大章节）；
/// 同一次游戏里保存并退出再继续不会重新算（实机核对过），所以 cheat 打开作弊模式后按同一条规则立即更新解锁章节数，
/// 不必重启游戏。B／C 面与 C 面的解锁按作弊模式实时判断，不用另外处理。
/// </summary>
internal static class ConsoleCommands {
    internal static readonly string[] Allowed = { "cheat", "hearts" };
    private const int MaxHearts = 999;

    internal static void Run(long id, JsonElement args) {
        string name = args.TryGetProperty("name", out JsonElement command) && command.ValueKind == JsonValueKind.String
            ? command.GetString() ?? "" : "";
        string[] rest = args.TryGetProperty("args", out JsonElement list) && list.ValueKind == JsonValueKind.Array
            ? list.EnumerateArray().Select(item => item.ValueKind == JsonValueKind.String ? item.GetString() ?? "" : item.GetRawText()).ToArray()
            : Array.Empty<string>();
        if (!Allowed.Contains(name))
            throw new ArgumentException($"console command '{name}' is not allowed; allowed: {string.Join(", ", Allowed)}");
        if (name == "cheat" && rest.Length != 0)
            throw new ArgumentException("cheat takes no arguments");
        if (name == "hearts" && (rest.Length > 1 || (rest.Length == 1 && !ValidCount(rest[0]))))
            throw new ArgumentException($"hearts takes at most one count between 0 and {MaxHearts}");
        SaveData? save = SaveData.Instance;
        if (save == null)
            throw new InvalidOperationException("no save file is loaded");
        bool cheatBefore = save.CheatMode;
        int heartsBefore = save.TotalHeartGems;
        Engine.Commands.ExecuteCommand(name, rest);
        if (name == "cheat" && save.CheatMode && save.UnlockedAreas_Safe < save.MaxArea)
            save.UnlockedAreas_Safe = save.MaxArea;
        IpcServer.Send(Reply.Ok(id, w => {
            w.WriteString("command", name);
            w.WriteNumber("slot", save.FileSlot);
            w.WriteString("level_set", save.LevelSet);
            w.WriteBoolean("cheat_mode_before", cheatBefore);
            w.WriteBoolean("cheat_mode", save.CheatMode);
            w.WriteNumber("hearts_before", heartsBefore);
            w.WriteNumber("hearts", save.TotalHeartGems);
            w.WriteNumber("unlocked_areas", save.UnlockedAreas_Safe);
            w.WriteNumber("unlocked_modes", save.UnlockedModes);
        }));
    }

    private static bool ValidCount(string text) =>
        text.Length is > 0 and <= 3 && text.All(char.IsAsciiDigit) && int.Parse(text) <= MaxHearts;
}
