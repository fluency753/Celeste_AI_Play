using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Text.Json;
using Celeste;
using Microsoft.Xna.Framework;
using Monocle;

namespace CelesteAI.Bridge;

/// <summary>把实体类型归成智能体易懂的几类，并给出字符地图里的符号。</summary>
internal static class EntityCatalog {
    public static readonly (char ch, string meaning)[] Legend = {
        ('#', "地形（实心）"),
        ('.', "空"),
        ('M', "Madeline"),
        ('=', "其他实心块（可能移动、坠落或可撞碎）"),
        ('-', "单向平台（可从下方穿过）"),
        ('^', "尖刺朝上"), ('v', "尖刺朝下"), ('<', "尖刺朝左"), ('>', "尖刺朝右"),
        ('*', "其他致死物（刺球、电网等）"),
        ('S', "弹簧"),
        ('o', "冲刺水晶"),
        ('O', "泡泡（助推）"),
        ('F', "羽毛"),
        ('~', "梦境块（冲刺可穿过）"),
        ('$', "收集品"),
        ('?', "其他可交互物"),
    };

    // 辅助 Mod 的实体多数不继承原版类型，原版的模式匹配认不出来，只能归成 other。这里按类型全名（连同基类链）归类，
    // 名单取自草莓酱用到的辅助 Mod，每一项都对照反编译代码核对过行为：碰到会死、恢复冲刺、弹射或助推、可拾取。
    // 先查名单再走原版匹配，所以继承原版类型但行为不同的（例如会致死的水）也能改归正确的类别。
    private static readonly Dictionary<string, string> ModCategories = new() {
        // 碰到即死（部分只在激活、未冲刺或未处于对应状态时致死，仍按危险物处理）
        ["VivHelper.Entities.CustomSpinner"] = "hazard",
        ["FrostHelper.CustomSpinner"] = "hazard",
        ["Celeste.Mod.IsaGrabBag.DreamSpinner"] = "hazard",
        ["Celeste.Mod.AdventureHelper.Entities.MultipleNodeTrackSpinner"] = "hazard",
        ["Celeste.Mod.MaxHelpingHand.Entities.GroupedTriggerSpikes"] = "hazard",
        ["Celeste.Mod.CommunalHelper.Entities.TimedTriggerSpikes"] = "hazard",
        ["VivHelper.Entities.CustomSpike"] = "hazard",
        ["Celeste.Mod.EmHelper.Entities.MonumentSpikes"] = "hazard",
        ["FactoryHelper.Entities.FactorySpike"] = "hazard",
        ["Celeste.Mod.StrawberryJam2021.Entities.DashThroughSpikes"] = "hazard",
        ["FrostHelper.CustomFireBarrier"] = "hazard",
        ["FrostHelper.CustomRisingLava"] = "hazard",
        ["Celeste.Mod.MaxHelpingHand.Entities.SidewaysLava"] = "hazard",
        ["Celeste.Mod.JackalHelper.Entities.DeadlyWater"] = "hazard",
        ["FactoryHelper.Entities.KillerDebris"] = "hazard",
        ["FrostHelper.ArbitraryShapeLightning"] = "hazard",
        ["Celeste.Mod.StrawberryJam2021.Entities.LaserEmitter"] = "hazard",
        ["Celeste.Mod.StrawberryJam2021.Entities.DarkMatter"] = "hazard",
        // 恢复冲刺或给予额外能力的可再生拾取物
        ["VivHelper.Entities.RefillWall"] = "refill",
        ["VivHelper.Entities.CustomRefill"] = "refill",
        ["LunaticHelper.CustomRefill"] = "refill",
        ["FrostHelper.PlusOneRefill"] = "refill",
        ["Celeste.Mod.BounceHelper.BounceRefill"] = "refill",
        ["Celeste.Mod.Anonhelper.CloudRefill"] = "refill",
        ["Celeste.Mod.Anonhelper.JellyRefill"] = "refill",
        ["Celeste.Mod.TwigHelper.Entities.ShroomRefill"] = "refill",
        // 助推泡泡与弹簧类
        ["FrostHelper.Entities.Boosters.GenericCustomBooster"] = "booster",
        ["Celeste.Mod.VortexHelper.Entities.PurpleBooster"] = "booster",
        ["Celeste.Mod.JungleHelper.Entities.BouncyShroom"] = "spring",
        // 收集品
        ["Celeste.Mod.CollabUtils2.Entities.MiniHeart"] = "collectible",
        // 弹球与可携带物
        ["FrostHelper.StaticBumper"] = "interactive",
        ["Celeste.Mod.VortexHelper.Entities.VortexBumper"] = "interactive",
        ["Celeste.Mod.JackalHelper.Entities.CardinalBumper"] = "interactive",
        ["VivHelper.Entities.BumperWrapper"] = "interactive",
        ["Celeste.Mod.VortexHelper.Entities.BowlPuffer"] = "interactive",
        ["Celeste.Mod.CavernHelper.CrystalBomb"] = "interactive",
    };
    private static readonly ConcurrentDictionary<Type, string?> ModCache = new();

    private static string? ModCategory(Entity e) => ModCache.GetOrAdd(e.GetType(), type => {
        for (Type? t = type; t != null && t != typeof(Entity); t = t.BaseType) {
            if (t.FullName is { } name && ModCategories.TryGetValue(name, out string? category)) {
                return category;
            }
        }
        return null;
    });

    public static string Category(Entity e) => ModCategory(e) ?? e switch {
        Killbox or Spikes or TriggerSpikes or CrystalStaticSpinner or DustStaticSpinner or RotateSpinner or TrackSpinner
            or Lightning or FireBall or Seeker or BadelineOldsite or AngryOshiro or FinalBoss or Snowball
            or SandwichLava or RisingLava => "hazard",
        Spring => "spring",
        Refill => "refill",
        Booster => "booster",
        FlyFeather => "feather",
        Strawberry or Key or HeartGem or Cassette or SummitGem => "collectible",
        DreamBlock => "dream_block",
        DashBlock or FallingBlock or ZipMover or MoveBlock or SwapBlock or CrumblePlatform or BounceBlock
            or StarJumpBlock or CassetteBlock or DashSwitch or FloatySpaceBlock or TempleGate => "dynamic_solid",
        JumpThru => "jumpthru",
        Solid => "solid",
        Bumper or Water or TheoCrystal or Glider or TouchSwitch or Puffer or Lookout or Payphone or NPC => "interactive",
        _ => "other",
    };

    public static char MapChar(Entity e, string category) => category switch {
        "hazard" when e is Spikes spikes => spikes.Direction switch {
            Spikes.Directions.Up => '^',
            Spikes.Directions.Down => 'v',
            Spikes.Directions.Left => '<',
            _ => '>',
        },
        "hazard" => '*',
        "spring" => 'S',
        "refill" => 'o',
        "booster" => 'O',
        "feather" => 'F',
        "collectible" => '$',
        "dream_block" => '~',
        "dynamic_solid" or "solid" => '=',
        "jumpthru" => '-',
        "interactive" => '?',
        _ => '\0',
    };

    public static void WriteProps(Utf8JsonWriter w, Entity e) {
        void Vec(string name, Vector2 v) {
            w.WriteStartArray(name);
            w.WriteNumberValue(v.X);
            w.WriteNumberValue(v.Y);
            w.WriteEndArray();
        }
        switch (e) {
            case Spikes spikes:
                w.WriteString("dir", spikes.Direction.ToString());
                break;
            case Spring spring:
                w.WriteString("orient", spring.Orientation.ToString());
                break;
            case Refill refill:
                w.WriteBoolean("twoDashes", refill.twoDashes);
                if (!refill.Collidable) {
                    w.WriteBoolean("collected", true);
                    w.WriteNumber("respawnTimer", refill.respawnTimer);
                }
                break;
            case Booster booster:
                w.WriteBoolean("red", booster.red);
                break;
            case ZipMover zip:
                // 轨道两端（实体左上角位置），以及当前进度 0~1；画面上轨道本来就画着
                Vec("start", zip.start);
                Vec("target", zip.target);
                w.WriteNumber("percent", zip.percent);
                break;
            case FallingBlock falling:
                w.WriteBoolean("triggered", falling.Triggered);
                w.WriteBoolean("falling", falling.HasStartedFalling);
                break;
            case DashBlock dashBlock:
                w.WriteBoolean("canDash", dashBlock.canDash);
                break;
            case DreamBlock dream:
                w.WriteBoolean("active", dream.playerHasDreamDash);
                if (dream.node is { } node) {
                    Vec("node", node);
                }
                break;
            case SwitchGate gate:
                Vec("node", gate.node);
                break;
            case TouchSwitch touch:
                w.WriteBoolean("activated", touch.Switch?.Activated ?? false);
                break;
            case BridgeTile tile:
                w.WriteBoolean("fallen", tile.Fallen);
                break;
        }
    }
}
