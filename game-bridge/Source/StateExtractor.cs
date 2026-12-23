using System;
using System.Collections.Generic;
using System.Runtime.CompilerServices;
using System.Text.Json;
using System.Threading;
using Celeste;
using Microsoft.Xna.Framework;
using Monocle;

namespace CelesteAI.Bridge;

internal sealed class SnapshotOptions {
    public bool Entities = true;
    public bool Tiles = true;
    /// <summary>视野外额外包含的像素边距。</summary>
    public int Margin = 16;
    /// <summary>true：地形与实体覆盖整个房间；false：只覆盖当前画面（外扩 Margin）。</summary>
    public bool Room = false;
    /// <summary>true：每个实体附带反射读出的全部状态字段（fields）。</summary>
    public bool Fields = false;
}

/// <summary>
/// 从当前帧读出 Madeline 状态、关卡信息、视野内实体与地形。
/// 视野或整房间范围由选项指定；实体当前不可见、暂未启用碰撞时仍报告其形状与状态。
/// </summary>
internal static class StateExtractor {
    private sealed record ChapterSessionId(long Value);
    private static readonly ConditionalWeakTable<Session, ChapterSessionId> ChapterSessions = new();
    private static long nextChapterSession;
    public const int ViewWidth = 320;
    public const int ViewHeight = 180;

    private static readonly string[] StateNames = {
        "Normal", "Climb", "Dash", "Swim", "Boost", "RedDash", "HitSquash", "Launch", "Pickup",
        "DreamDash", "SummitLaunch", "Dummy", "IntroWalk", "IntroJump", "IntroRespawn", "IntroWakeUp",
        "BirdDashTutorial", "Frozen", "ReflectionFall", "StarFly", "TempleFall", "CassetteFly", "Attract",
        "IntroMoonJump", "FlingBird", "IntroThinkForABit",
    };

    public static string StateName(int state) =>
        state >= 0 && state < StateNames.Length ? StateNames[state] : $"Custom{state}";

    public static Player? GetPlayer(Level level) => level.Tracker.GetEntity<Player>();

    /// <summary>按角色实际控制状态判断，剧情标记不代表失控。</summary>
    public static bool IsControllable(Level? level, Player? player) => PlayerControl.IsControllable(level, player);

    /// <summary>整个房间（外扩 margin）。</summary>
    public static Rectangle RoomRect(Level level, int margin) {
        Rectangle b = level.Bounds;
        return new Rectangle(b.X - margin, b.Y - margin, b.Width + margin * 2, b.Height + margin * 2);
    }

    public static Rectangle ScopeRect(Level level, SnapshotOptions opt) =>
        opt.Room ? RoomRect(level, opt.Margin) : ViewRect(level, opt.Margin);

    public static Rectangle ViewRect(Level level, int margin) {
        Vector2 cam = level.Camera.Position;
        return new Rectangle((int) MathF.Floor(cam.X) - margin, (int) MathF.Floor(cam.Y) - margin,
            ViewWidth + margin * 2, ViewHeight + margin * 2);
    }

    public static void WriteSnapshot(Utf8JsonWriter w, SnapshotOptions opt) {
        w.WriteNumber("frame", Bridge.Frame);
        ReloadBoundary.Write(w);
        SummitEpilogue.Write(w, Engine.Scene);
        w.WriteBoolean("saving", UserIO.Saving);
        // 1.28.0：关卡里确认了「保存并退出」、还没从存档继续回到关卡（标题、选存档、载入途中都为 true）
        w.WriteBoolean("saveQuitPending", SaveQuitReentry.Pending);
        w.WriteBoolean("frozen", Bridge.Frozen);
        w.WriteString("scene", Engine.Scene?.GetType().Name ?? "none");
        w.WriteString("input_format", Bridge.CurrentInput.Tas ? "celeste_tas" : "celeste_ai");
        MapTaskBoundary.Write(w);
        StoryText.Write(w, Engine.Scene);
        w.WriteString("storyInput", StoryText.InputNode(Engine.Scene));
        w.WriteString("storyDecision", StoryText.DecisionNode(Engine.Scene));

        if (SaveData.Instance is { } save) {
            w.WriteStartObject("save");
            w.WriteString("name", save.Name);
            w.WriteNumber("slot", save.FileSlot);
            w.WriteNumber("fileTimeTicks", save.Time);
            w.WritePropertyName("visited_maps");
            JsonSerializer.Serialize(w, VisitedMaps.Read(save));
            // 存档文件在磁盘上的位置（主控在开跑前备份它）
            try {
                string file = UserIO.GetSaveFilePath(SaveData.GetFilename(save.FileSlot));
                w.WriteString("file", file);
            } catch (Exception) {
                w.WriteNull("file");
            }
            w.WriteEndObject();
        } else {
            w.WriteNull("save");
        }

        if (Engine.Scene is Overworld overworld) {
            WriteMenu(w, overworld);
        } else if (CampaignMods.InGameChapterPanel(Engine.Scene) is { } embedded) {
            w.WriteStartObject("mapPanel");
            w.WriteString("sid", embedded.Panel.Area.SID);
            w.WriteNumber("mode", (int)embedded.Panel.Area.Mode);
            w.WriteString("name", embedded.Panel.Data is { } data ? Bridge.CleanName(data.Name) : embedded.Panel.Area.SID);
            w.WriteBoolean("ready", SceneControl.MenuReady(embedded.World));
            w.WriteBoolean("selectingMode", embedded.Panel.selectingMode);
            w.WriteNumber("checkpoint", embedded.Panel.checkpoint);
            w.WriteNumber("checkpointCount", embedded.Panel.checkpoints?.Count ?? 0);
            w.WriteEndObject();
        }
        if (Engine.Scene is AreaComplete { Session: { } session }) {
            w.WriteStartObject("completion");
            w.WriteString("sid", session.Area.SID);
            w.WriteNumber("mode", (int)session.Area.Mode);
            w.WriteString("side", session.Area.Mode switch { AreaMode.Normal => "A", AreaMode.BSide => "B", _ => "C" });
            w.WriteString("room", session.Level);
            w.WriteNumber("chapterTimeTicks", session.Time);
            w.WriteBoolean("chapterTimeValid", session.StartedFromBeginning);
            w.WriteBoolean("chapterRecordedFromStart", Bridge.RecordedFromChapterStart(session));
            w.WriteEndObject();
        }

        // 暂停菜单（关卡内或序章开场）：主控据此像玩家一样"暂停 → 下移 → 跳过剧情"
        TextMenu? pauseMenu = Engine.Scene switch {
            Level { Paused: true } paused => StoryText.SceneEntity<TextMenu>(paused),
            IntroVignette vignette => vignette.menu,
            _ => null,
        };
        if (pauseMenu != null) {
            WritePauseMenu(w, pauseMenu);
        }

        if (Engine.Scene is not Level level) {
            w.WriteNull("level");
            w.WriteNull("player");
            w.WriteBoolean("controllable", false);
            return;
        }

        Player? player = GetPlayer(level);
        WriteLevel(w, level);
        WritePlayer(w, level, player);
        w.WriteBoolean("controllable", IsControllable(level, player));

        if (opt.Room) {
            WriteRoomExtras(w, level);
        }

        if (opt.Entities || opt.Tiles) {
            Rectangle scope = ScopeRect(level, opt);
            List<EntityInfo> entities = CollectEntities(level, scope);
            if (opt.Entities) {
                WriteEntities(w, entities, opt.Fields);
            }
            if (opt.Tiles) {
                WriteTiles(w, level, player, entities, opt);
            }
            CollisionSnapshot.Write(w, Bridge.Frame, level.Session.Area.SID, level.Session.Level, scope,
                opt.Room, level.SolidTiles, level.Entities, player, opt.Tiles, opt.Entities);
        }
    }

    /// <summary>菜单场景的当前页面；在选档页额外给出光标与各槽位，供主控用固定宏导航。</summary>
    private static void WriteMenu(Utf8JsonWriter w, Overworld overworld) {
        w.WriteStartObject("menu");
        w.WriteString("current", overworld.Current?.GetType().Name);
        w.WriteString("next", overworld.Next?.GetType().Name);
        w.WriteBoolean("ready", SceneControl.MenuReady(overworld));
        if (overworld.Current is OuiMainMenu main) {
            // Buttons are created when the menu is entered; this snapshot is also
            // written from the game loop (step results), where a throw is fatal.
            List<MenuButton> mainButtons = main.Buttons ?? new List<MenuButton>();
            w.WriteBoolean("focused", main.Focused && main.Selected);
            w.WriteNumber("selection", mainButtons.FindIndex(b => b?.Selected == true));
            w.WriteStartArray("buttons");
            for (int i = 0; i < mainButtons.Count; i++) {
                MenuButton? button = mainButtons[i];
                if (button == null) continue;
                w.WriteStartObject();
                w.WriteNumber("index", i);
                if (button is MainMenuSmallButton small) w.WriteString("id", small.LabelName);
                w.WriteBoolean("ready", button.Scene == overworld && button.canAcceptInput);
                w.WriteNumber("L", button.LeftButton == null ? -1 : mainButtons.IndexOf(button.LeftButton));
                w.WriteNumber("R", button.RightButton == null ? -1 : mainButtons.IndexOf(button.RightButton));
                w.WriteNumber("U", button.UpButton == null ? -1 : mainButtons.IndexOf(button.UpButton));
                w.WriteNumber("D", button.DownButton == null ? -1 : mainButtons.IndexOf(button.DownButton));
                w.WriteEndObject();
            }
            w.WriteEndArray();
        }
        if (overworld.Current is OuiChapterSelect chapterSelect) {
            w.WriteNumber("area", chapterSelect.area); // 0 = 序章，1 = 1 被遗弃之城，2 = 2 旧址……
        }
        if (overworld.Current is OuiChapterPanel panel) {
            w.WriteNumber("panelArea", panel.Area.ID);
            w.WriteString("panelSide", panel.Area.Mode.ToString());
            // Navigation input, not the raw Enter/Start used to skip the stats animation.
            w.WriteBoolean("panelReady", panel.initialized && panel.Selected && panel.Focused && !panel.instantClose);
            w.WriteStartArray("panelModes");
            if (panel.modes != null)
                foreach (var option in panel.modes) w.WriteStringValue(option.ID);
            w.WriteEndArray();
            w.WriteBoolean("panelSelectingMode", panel.selectingMode);
            w.WriteNumber("panelCheckpoint", panel.checkpoint);
            w.WriteNumber("panelCheckpointCount", panel.checkpoints?.Count ?? 0);
        }
        if (overworld.Current is OuiFileSelect fileSelect && fileSelect.Slots != null) {
            w.WriteNumber("slotIndex", fileSelect.SlotIndex);
            w.WriteBoolean("slotSelected", fileSelect.SlotSelected);
            w.WriteStartArray("slots");
            for (int i = 0; i < fileSelect.Slots.Length; i++) {
                OuiFileSelectSlot? slot = fileSelect.Slots[i];
                if (slot == null) continue;
                w.WriteStartObject();
                w.WriteNumber("index", i);
                w.WriteNumber("fileSlot", slot.FileSlot);
                w.WriteString("name", slot.Name);
                w.WriteBoolean("exists", slot.Exists);
                w.WriteBoolean("startingGame", slot.StartingGame);
                w.WritePropertyName("visited_maps");
                JsonSerializer.Serialize(w, VisitedMaps.ReadCandidate(slot));
                w.WriteEndObject();
            }
            w.WriteEndArray();
            if (fileSelect.SlotIndex >= 0 && fileSelect.SlotIndex < fileSelect.Slots.Length
                && fileSelect.Slots[fileSelect.SlotIndex] is { selected: true, buttons: { } buttons } current) {
                w.WriteNumber("buttonIndex", current.buttonIndex);
                w.WriteStartArray("buttons");
                foreach (OuiFileSelectSlot.Button button in buttons) {
                    w.WriteStringValue(button.Label);
                }
                w.WriteEndArray();
            }
        }
        w.WriteEndObject();
    }

    /// <summary>暂停菜单中可识别的按钮：按当前语言的显示文本反查对话键。</summary>
    private static readonly string[] PauseMenuKeys = {
        "menu_pause_resume", "menu_pause_skip_cutscene", "menu_pause_retry", "menu_pause_assist",
        "menu_pause_variant", "menu_pause_options", "menu_pause_restartarea", "menu_pause_savequit",
        "menu_pause_return", "menu_pause_modoptions", "menu_pause_restartdemo",
        "intro_vignette_resume", "intro_vignette_skip", "intro_vignette_quit",
    };

    internal static void WritePauseMenu(Utf8JsonWriter w, TextMenu menu) {
        var ids = new Dictionary<string, string>();
        foreach (string key in PauseMenuKeys) {
            if (Dialog.Has(key)) {
                ids.TryAdd(Dialog.Clean(key), key);
            }
        }
        w.WriteStartObject("pauseMenu");
        w.WriteBoolean("focused", menu.Focused);
        w.WriteNumber("selection", menu.Selection);
        w.WriteStartArray("items");
        for (int i = 0; i < menu.Items.Count; i++) {
            TextMenu.Item item = menu.Items[i];
            string label = item switch {
                TextMenu.Button button => button.Label,
                TextMenu.Header header => header.Title,
                _ => item.SearchLabel() ?? item.GetType().Name,
            };
            w.WriteStartObject();
            w.WriteNumber("index", i);
            w.WriteString("label", label);
            if (CampaignMods.IsPauseHintItem(item)) {
                w.WriteString("id", CampaignMods.PauseHintMenuId);
            } else if (label != null && ids.TryGetValue(label, out string? id)) {
                w.WriteString("id", id);
            }
            w.WriteBoolean("selectable", item.Selectable);
            w.WriteBoolean("disabled", item.Disabled);
            w.WriteEndObject();
        }
        w.WriteEndArray();
        w.WriteEndObject();
    }

    private static void WriteLevel(Utf8JsonWriter w, Level level) {
        Session s = level.Session;
        w.WriteStartObject("level");
        w.WriteString("sid", s.Area.SID);
        w.WriteNumber("mode", (int)s.Area.Mode);
        w.WriteNumber("chapter", s.Area.ChapterIndex);
        w.WriteString("side", s.Area.Mode switch { AreaMode.Normal => "A", AreaMode.BSide => "B", _ => "C" });
        w.WriteString("room", s.Level);
        Rectangle b = level.Bounds;
        WriteRect(w, "bounds", b.X, b.Y, b.Width, b.Height);
        w.WriteStartArray("camera");
        w.WriteNumberValue(Round(level.Camera.X));
        w.WriteNumberValue(Round(level.Camera.Y));
        w.WriteEndArray();
        w.WriteBoolean("inCutscene", level.InCutscene);
        w.WriteBoolean("skippingCutscene", level.SkippingCutscene);
        w.WriteBoolean("paused", level.Paused);
        w.WriteStartArray("wind");
        w.WriteNumberValue(level.Wind.X);
        w.WriteNumberValue(level.Wind.Y);
        w.WriteEndArray();
        w.WriteBoolean("canPause", level.CanPause);
        Textbox? textbox = level.Entities.FindFirst<Textbox>();
        w.WriteBoolean("dialogOpen", textbox != null);
        w.WriteBoolean("dialogWaiting", StoryText.DialogueReady(textbox));
        CS06_Campfire? campfire = level.Entities.FindFirst<CS06_Campfire>();
        bool choices = campfire?.currentOptions is { Count: > 0 };
        w.WriteNumber("dialogChoiceIndex", choices ? campfire!.currentOptionIndex : -1);
        w.WriteBoolean("dialogChoiceReady", choices && !level.Paused && campfire!.optionEase >= 0.999f);
        w.WriteStartArray("dialogChoices");
        if (choices) {
            for (int i = 0; i < campfire!.currentOptions.Count; i++) {
                var option = campfire.currentOptions[i];
                w.WriteStartObject();
                w.WriteNumber("index", i);
                w.WriteString("text", Dialog.Clean(option.Question.Ask));
                w.WriteBoolean("selected", i == campfire.currentOptionIndex);
                w.WriteEndObject();
            }
        }
        w.WriteEndArray();
        w.WriteBoolean("transitioning", level.Transitioning);
        w.WriteBoolean("screenWipe", level.Wipe != null);
        w.WriteBoolean("frozen", level.Frozen);
        // 冻结帧（冲刺开始、吃水晶、撞碎冲刺砖等）：剩余秒数，以及接下来还会冻结几帧
        w.WriteNumber("freezeTimer", Engine.FreezeTimer);
        w.WriteNumber("freezeFrames", Engine.FreezeTimer <= 0f ? 0
            : (int) Math.Ceiling(Engine.FreezeTimer / Engine.RawDeltaTime - 1e-4f));
        w.WriteBoolean("completed", level.Completed);
        w.WriteNumber("chapterTimeTicks", s.Time);
        w.WriteBoolean("chapterTimeValid", s.StartedFromBeginning);
        w.WriteBoolean("chapterRecordedFromStart", Bridge.RecordedFromChapterStart(s));
        w.WriteNumber("chapterSessionId", ChapterSessions.GetValue(s,
            _ => new ChapterSessionId(Interlocked.Increment(ref nextChapterSession))).Value);
        w.WriteNumber("deaths", s.Deaths);
        w.WriteNumber("deathsInRoom", s.DeathsInCurrentLevel);
        w.WriteEndObject();
    }

    private static void WritePlayer(Utf8JsonWriter w, Level level, Player? p) {
        if (p == null) {
            w.WriteNull("player");
            return;
        }

        w.WriteStartObject("player");
        w.WriteStartArray("pos");
        w.WriteNumberValue(p.Position.X + p.PositionRemainder.X);
        w.WriteNumberValue(p.Position.Y + p.PositionRemainder.Y);
        w.WriteEndArray();
        w.WriteStartArray("speed");
        w.WriteNumberValue(p.Speed.X);
        w.WriteNumberValue(p.Speed.Y);
        w.WriteEndArray();
        int st = p.StateMachine.State;
        w.WriteString("state", StateName(st));
        w.WriteNumber("stateId", st);
        w.WriteNumber("dashes", p.Dashes);
        w.WriteNumber("maxDashes", p.MaxDashes);
        w.WriteNumber("stamina", Round(p.Stamina, 2));
        w.WriteBoolean("onGround", p.onGround);
        w.WriteString("facing", p.Facing == Facings.Right ? "R" : "L");
        w.WriteBoolean("ducking", p.Ducking);
        w.WriteBoolean("canDash", p.CanDash);
        w.WriteBoolean("dead", p.Dead);
        w.WriteBoolean("inControl", p.InControl);
        w.WriteString("holding", p.Holding?.Entity?.GetType().Name);
        w.WriteBoolean("wallLeft", p.CollideCheck<Solid>(p.Position - Vector2.UnitX));
        w.WriteBoolean("wallRight", p.CollideCheck<Solid>(p.Position + Vector2.UnitX));
        Collider c = p.Collider;
        WriteRect(w, "hitbox", Round(c.AbsoluteLeft), Round(c.AbsoluteTop), Round(c.Width), Round(c.Height));
        w.WriteStartObject("timers");
        w.WriteNumber("jumpGrace", Frames(p.jumpGraceTimer));
        w.WriteNumber("varJump", Frames(p.varJumpTimer));
        w.WriteNumber("dashCooldown", Frames(p.dashCooldownTimer));
        w.WriteEndObject();
        WritePlayerInternal(w, p);
        w.WriteEndObject();
    }

    /// <summary>Madeline 的内部状态（原始数值，计时器单位为秒），供智能体的模拟器从任意时刻接着推演。</summary>
    private static void WritePlayerInternal(Utf8JsonWriter w, Player p) {
        void Vec(string name, Vector2 v) {
            w.WriteStartArray(name);
            w.WriteNumberValue(v.X);
            w.WriteNumberValue(v.Y);
            w.WriteEndArray();
        }
        w.WriteStartObject("internal");
        Vec("position", p.Position);
        Vec("remainder", p.PositionRemainder);
        Vec("speed", p.Speed);
        Vec("liftSpeed", p.LiftSpeed);
        w.WriteNumber("liftSpeedTimer", p.liftSpeedTimer);
        Vec("dashDir", p.DashDir);
        Vec("lastAim", p.lastAim);
        w.WriteNumber("moveX", p.moveX);
        w.WriteBoolean("onGround", p.onGround);
        w.WriteBoolean("wasOnGround", p.wasOnGround);
        w.WriteNumber("jumpGraceTimer", p.jumpGraceTimer);
        w.WriteNumber("varJumpTimer", p.varJumpTimer);
        w.WriteNumber("varJumpSpeed", p.varJumpSpeed);
        w.WriteBoolean("autoJump", p.AutoJump);
        w.WriteNumber("autoJumpTimer", p.AutoJumpTimer);
        w.WriteNumber("maxFall", p.maxFall);
        w.WriteNumber("dashCooldownTimer", p.dashCooldownTimer);
        w.WriteNumber("dashRefillCooldownTimer", p.dashRefillCooldownTimer);
        w.WriteNumber("dashAttackTimer", p.dashAttackTimer);
        w.WriteBoolean("dashStartedOnGround", p.dashStartedOnGround);
        w.WriteNumber("forceMoveX", p.forceMoveX);
        w.WriteNumber("forceMoveXTimer", p.forceMoveXTimer);
        w.WriteNumber("wallSlideTimer", p.wallSlideTimer);
        w.WriteNumber("wallSlideDir", p.wallSlideDir);
        w.WriteNumber("wallSpeedRetentionTimer", p.wallSpeedRetentionTimer);
        w.WriteNumber("wallSpeedRetained", p.wallSpeedRetained);
        w.WriteNumber("wallBoostDir", p.wallBoostDir);
        w.WriteNumber("wallBoostTimer", p.wallBoostTimer);
        w.WriteNumber("climbNoMoveTimer", p.climbNoMoveTimer);
        w.WriteNumber("hopWaitX", p.hopWaitX);
        w.WriteNumber("hopWaitXSpeed", p.hopWaitXSpeed);
        w.WriteNumber("noWindTimer", p.noWindTimer);
        w.WriteNumber("lowFrictionStopTimer", p.lowFrictionStopTimer);
        w.WriteNumber("minHoldTimer", p.minHoldTimer);
        w.WriteEndObject();
    }

    private const int NeighborGap = 24;

    /// <summary>整房间模式的附加信息：相邻房间（用来确定出口）、重生点、触发器。</summary>
    /// <remarks>相邻房间与本房间之间可能隔着几个像素（1A 开头几个房间上下相隔 4 像素）：游戏换房时是在 Madeline
    /// 中心外侧 8（左右）或 12（上下）像素处找房间（Level.EnforceBounds），所以这里把边界外扩 24 像素找。</remarks>
    private static void WriteRoomExtras(Utf8JsonWriter w, Level level) {
        Session session = level.Session;
        Rectangle b = level.Bounds;
        Rectangle touch = new(b.X - NeighborGap, b.Y - NeighborGap, b.Width + 2 * NeighborGap, b.Height + 2 * NeighborGap);
        w.WriteStartArray("neighbors");
        foreach (LevelData data in session.MapData.Levels) {
            if (data.Name == session.Level || !data.Bounds.Intersects(touch)) continue;
            w.WriteStartObject();
            w.WriteString("room", data.Name);
            WriteRect(w, "bounds", data.Bounds.X, data.Bounds.Y, data.Bounds.Width, data.Bounds.Height);
            w.WriteEndObject();
        }
        w.WriteEndArray();

        w.WriteStartArray("spawns");
        foreach (Vector2 spawn in session.LevelData?.Spawns ?? new List<Vector2>()) {
            w.WriteStartArray();
            w.WriteNumberValue(spawn.X);
            w.WriteNumberValue(spawn.Y);
            w.WriteEndArray();
        }
        w.WriteEndArray();
        if (session.RespawnPoint is { } respawn) {
            w.WriteStartArray("respawnPoint");
            w.WriteNumberValue(respawn.X);
            w.WriteNumberValue(respawn.Y);
            w.WriteEndArray();
        }

        w.WriteStartArray("triggers");
        foreach (Entity e in level.Entities) {
            if (e is not Trigger trigger || trigger.Collider == null) continue;
            w.WriteStartObject();
            w.WriteString("type", trigger.GetType().Name);
            WriteRect(w, "rect", Round(trigger.Collider.AbsoluteLeft), Round(trigger.Collider.AbsoluteTop),
                Round(trigger.Collider.Width), Round(trigger.Collider.Height));
            w.WriteEndObject();
        }
        w.WriteEndArray();
    }

    internal readonly record struct EntityInfo(Entity Entity, string Type, string Category, float X, float Y, float W, float H, string Shape, float Radius);

    private static List<EntityInfo> CollectEntities(Level level, Rectangle view) {
        var list = new List<EntityInfo>();
        foreach (Entity e in level.Entities) {
            // 圆刺等实体会按距离临时关闭碰撞；完整房间数据不能把它们当成不存在。
            if (!EntityGeometry.Include(e)) {
                continue;
            }
            Collider c = e.Collider;
            var rect = new Rectangle((int) MathF.Floor(c.AbsoluteLeft), (int) MathF.Floor(c.AbsoluteTop),
                (int) MathF.Ceiling(c.Width), (int) MathF.Ceiling(c.Height));
            if (!rect.Intersects(view)) {
                continue;
            }
            string shape = c switch { Circle => "circle", ColliderList => "list", Grid => "grid", _ => "rect" };
            float radius = c is Circle circle ? circle.Radius : 0f;
            list.Add(new EntityInfo(e, e.GetType().Name, EntityCatalog.Category(e),
                c.AbsoluteLeft, c.AbsoluteTop, c.Width, c.Height, shape, radius));
        }
        return list;
    }

    private static void WriteEntities(Utf8JsonWriter w, List<EntityInfo> entities, bool fields) {
        w.WriteStartArray("entities");
        foreach (EntityInfo info in entities) {
            w.WriteStartObject();
            w.WriteNumber("id", EntityState.IdOf(info.Entity));
            w.WriteString("type", info.Type);
            w.WriteString("cat", info.Category);
            w.WriteNumber("x", Round(info.X));
            w.WriteNumber("y", Round(info.Y));
            w.WriteNumber("w", Round(info.W));
            w.WriteNumber("h", Round(info.H));
            w.WriteBoolean("collidable", info.Entity.Collidable);
            if (info.Entity.Collider is ColliderList) {
                w.WritePropertyName("collider");
                EntityGeometry.Write(w, info.Entity.Collider);
            }
            if (info.Shape != "rect") {
                w.WriteString("shape", info.Shape);
            }
            if (info.Radius > 0) {
                w.WriteNumber("r", Round(info.Radius));
            }
            if (!info.Entity.Visible) {
                w.WriteBoolean("visible", false);
            }
            if (info.Entity.Collider is ColliderList parts) {
                // 组合碰撞箱：逐个给出（只列矩形部分）
                w.WriteStartArray("parts");
                foreach (Collider part in parts.colliders) {
                    if (part is not Hitbox) continue;
                    w.WriteStartArray();
                    w.WriteNumberValue(Round(part.AbsoluteLeft));
                    w.WriteNumberValue(Round(part.AbsoluteTop));
                    w.WriteNumberValue(Round(part.Width));
                    w.WriteNumberValue(Round(part.Height));
                    w.WriteEndArray();
                }
                w.WriteEndArray();
            }
            EntityCatalog.WriteProps(w, info.Entity);
            if (fields) {
                EntityState.WriteFields(w, info.Entity);
            }
            w.WriteEndObject();
        }
        w.WriteEndArray();
    }

    /// <summary>视野内的字符地图，8 像素一格；地形之外叠加主要实体与 Madeline。</summary>
    private static void WriteTiles(Utf8JsonWriter w, Level level, Player? player, List<EntityInfo> entities, SnapshotOptions opt) {
        Rectangle view = ScopeRect(level, opt);
        const int cell = 8;
        int originX = (int) MathF.Floor(view.Left / (float) cell) * cell;
        int originY = (int) MathF.Floor(view.Top / (float) cell) * cell;
        int cols = (int) MathF.Ceiling((view.Right - originX) / (float) cell);
        int rows = (int) MathF.Ceiling((view.Bottom - originY) / (float) cell);
        var map = new char[rows, cols];

        Grid? grid = level.SolidTiles?.Collider as Grid;
        for (int r = 0; r < rows; r++) {
            for (int col = 0; col < cols; col++) {
                map[r, col] = '.';
                if (grid == null) continue;
                int gx = (int) MathF.Floor((originX + col * cell + 4 - grid.AbsoluteLeft) / grid.CellWidth);
                int gy = (int) MathF.Floor((originY + r * cell + 4 - grid.AbsoluteTop) / grid.CellHeight);
                if (gx >= 0 && gy >= 0 && gx < grid.CellsX && gy < grid.CellsY && grid[gx, gy]) {
                    map[r, col] = '#';
                }
            }
        }

        foreach (EntityInfo info in entities) {
            char ch = EntityCatalog.MapChar(info.Entity, info.Category);
            if (ch == '\0') continue;
            Paint(map, originX, originY, cell, rows, cols, info.X, info.Y, info.W, info.H, ch, overwriteTiles: false);
        }
        if (player is { Collider: { } pc }) {
            Paint(map, originX, originY, cell, rows, cols, pc.AbsoluteLeft, pc.AbsoluteTop, pc.Width, pc.Height, 'M', overwriteTiles: true);
        }

        w.WriteStartObject("tiles");
        w.WriteString("scope", opt.Room ? "room" : "view");
        w.WriteStartArray("origin");
        w.WriteNumberValue(originX);
        w.WriteNumberValue(originY);
        w.WriteEndArray();
        w.WriteNumber("cell", cell);
        w.WriteStartArray("rows");
        var line = new char[cols];
        for (int r = 0; r < rows; r++) {
            for (int col = 0; col < cols; col++) line[col] = map[r, col];
            w.WriteStringValue(new string(line));
        }
        w.WriteEndArray();
        w.WriteStartObject("legend");
        foreach (var (ch, meaning) in EntityCatalog.Legend) {
            w.WriteString(ch.ToString(), meaning);
        }
        w.WriteEndObject();
        w.WriteEndObject();
    }

    private static void Paint(char[,] map, int ox, int oy, int cell, int rows, int cols,
        float x, float y, float width, float height, char ch, bool overwriteTiles) {
        int c0 = (int) MathF.Floor((x - ox) / cell);
        int r0 = (int) MathF.Floor((y - oy) / cell);
        int c1 = (int) MathF.Ceiling((x + Math.Max(width, 1f) - ox) / cell) - 1;
        int r1 = (int) MathF.Ceiling((y + Math.Max(height, 1f) - oy) / cell) - 1;
        for (int r = Math.Max(r0, 0); r <= Math.Min(r1, rows - 1); r++) {
            for (int c = Math.Max(c0, 0); c <= Math.Min(c1, cols - 1); c++) {
                if (overwriteTiles || map[r, c] == '.') {
                    map[r, c] = ch;
                }
            }
        }
    }

    /// <summary>逐帧轨迹里的一行：帧号、坐标、速度、状态、冲刺数、是否着地。</summary>
    public static void WriteTrajectoryRow(Utf8JsonWriter w, long frame, Player? p) {
        w.WriteStartArray();
        w.WriteNumberValue(frame);
        if (p == null) {
            w.WriteNullValue();
        } else {
            // 全精度：智能体用它校准自己写的模拟器
            w.WriteNumberValue(p.Position.X + p.PositionRemainder.X);
            w.WriteNumberValue(p.Position.Y + p.PositionRemainder.Y);
            w.WriteNumberValue(p.Speed.X);
            w.WriteNumberValue(p.Speed.Y);
            w.WriteStringValue(StateName(p.StateMachine.State));
            w.WriteNumberValue(p.Dashes);
            w.WriteNumberValue(p.onGround ? 1 : 0);
        }
        w.WriteEndArray();
    }

    private static void WriteRect(Utf8JsonWriter w, string name, double x, double y, double width, double height) {
        w.WriteStartArray(name);
        w.WriteNumberValue(x);
        w.WriteNumberValue(y);
        w.WriteNumberValue(width);
        w.WriteNumberValue(height);
        w.WriteEndArray();
    }

    private static int Frames(float seconds) => seconds <= 0f ? 0 : (int) MathF.Ceiling(seconds * 60f - 0.0001f);

    private static double Round(float v, int digits = 2) => Math.Round(v, digits);
}
