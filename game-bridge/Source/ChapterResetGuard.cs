using System;
using System.Collections.Generic;
using System.Linq;
using System.Reflection;
using System.Runtime.CompilerServices;
using Celeste;
using Mono.Cecil;
using Mono.Cecil.Cil;
using MonoMod.Utils;

namespace CelesteAI.Bridge;

/// <summary>Identify the native callback, never the localized text displayed on its button.</summary>
internal static class ChapterResetGuard {
    private sealed record Binding(string Key, string? Action, FieldInfo[] Owner, FieldInfo? RestartArea);
    private sealed record RegisteredRetry(Level Level, Session Session, Action Callback, object NativeTarget);
    private static Dictionary<MethodInfo, Binding> bindings = new();
    private static readonly ConditionalWeakTable<TextMenu.Item, RegisteredRetry> registeredRetries = new();
    private static bool dispatchReady, identitiesReady, settingsReady;
    public static bool Available { get => dispatchReady && identitiesReady; set => dispatchReady = value; }
    /// <summary>The settings submenus (options, mod options, assist, variants) are recognized by their native callbacks.</summary>
    public static bool SettingsAvailable => Available && settingsReady;
    public const string SettingsAction = "settings_menu";
    private static readonly Dictionary<string, string?> Roles = new() {
        ["menu_pause_restartarea"] = "restart_chapter", ["menu_pause_return"] = "return_to_map",
        ["menu_pause_savequit"] = "save_quit", ["intro_vignette_quit"] = "return_to_map",
        ["menu_pause_resume"] = null, ["menu_pause_retry"] = null, ["menu_pause_skip_cutscene"] = null,
        ["intro_vignette_resume"] = null, ["intro_vignette_skip"] = null,
    };
    // Submenus that change key bindings, grab mode, assists or mod settings (the bridge and runtime among them).
    private static readonly HashSet<string> SettingsRoles = new() {
        "menu_pause_options", "menu_pause_assist", "menu_pause_variant", "menu_pause_modoptions",
    };

    internal static bool Initialize() {
        identitiesReady = false;
        settingsReady = false;
        bindings = new();
        var settingsFound = new HashSet<string>();
        try {
            var found = settingsFound;
            ReadConstruction(typeof(Level).GetMethod("orig_Pause", All)!, false, found);
            ReadConstruction(typeof(Level).GetMethod("GiveUp", All)!, true, found);
            ReadConstruction(typeof(IntroVignette).GetMethod("OpenMenu", All)!, false, found);
            if (Roles.Keys.Any(key => !found.Contains(key)) || !found.Contains("menu_restart_continue") || !found.Contains("menu_restart_cancel"))
                throw new InvalidOperationException("Native menu construction is missing required action callbacks");
            identitiesReady = true;
        } catch (Exception e) {
            bindings.Clear();
            Log.Error("chapter reset guard native callback identities unavailable: " + e);
        }
        if (identitiesReady) {
            // Mod Options is added by Everest's core module, not by Level.orig_Pause. Missing it only disables
            // the settings guard (reported separately in hello); the reset guard stays available.
            try {
                MethodInfo? modOptions = typeof(Celeste.Mod.Core.CoreModule).GetMethod("CreatePauseMenuButtons", All);
                if (modOptions == null) throw new InvalidOperationException("Everest CoreModule.CreatePauseMenuButtons not found");
                ReadConstruction(modOptions, false, found: settingsFound);
                settingsReady = SettingsRoles.All(settingsFound.Contains);
                if (!settingsReady)
                    Log.Error("settings menu guard missing callbacks: " + string.Join(", ", SettingsRoles.Where(k => !settingsFound.Contains(k))));
            } catch (Exception e) {
                Log.Error("settings menu guard unavailable: " + e);
            }
        }
        return identitiesReady;
    }

    private const BindingFlags All = BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Instance | BindingFlags.Static;

    private static void ReadConstruction(MethodInfo method, bool giveUp, HashSet<string> found) {
        using var body = new DynamicMethodDefinition(method);
        string? key = null;
        MethodInfo? callback = null;
        int confirmations = 0;
        foreach (var instruction in body.Definition.Body.Instructions) {
            if (instruction.OpCode == OpCodes.Ldstr && instruction.Operand is string text)
                key = Roles.ContainsKey(text) || SettingsRoles.Contains(text) ? text : giveUp ? text switch {
                    "menu_restart_continue" or "menu_return_continue" => "menu_restart_continue",
                    "menu_restart_cancel" or "menu_return_cancel" => "menu_restart_cancel", _ => null,
                } : null;
            if (instruction.OpCode == OpCodes.Ldftn && instruction.Operand is MethodReference reference)
                callback = reference.ResolveReflection() as MethodInfo;
            if (instruction.Operand is not MethodReference call || call.Name != "Pressed" ||
                    call.DeclaringType.FullName != typeof(TextMenu.Item).FullName!.Replace('+' , '/')) continue;
            if (giveUp) confirmations++;
            if (key != null) {
                if (callback == null || callback.Module.Assembly != typeof(Level).Assembly)
                    throw new InvalidOperationException("Native menu callback could not be resolved: " + key);
                var owner = FindOwner(callback.DeclaringType!, new HashSet<Type>());
                if (owner == null)
                    throw new InvalidOperationException("Native menu callback has no scene owner: " + key);
                FieldInfo? restart = key == "menu_restart_continue" ? callback.DeclaringType!.GetField("restartArea", All) : null;
                if (key == "menu_restart_continue" && restart?.FieldType != typeof(bool))
                    throw new InvalidOperationException("Native confirmation callback has no restartArea choice");
                if (restart != null) {
                    using var effect = new DynamicMethodDefinition(callback);
                    if (!effect.Definition.Body.Instructions.Any(ins => ins.OpCode == OpCodes.Ldfld &&
                            ins.Operand is FieldReference field && field.ResolveReflection() == restart))
                        throw new InvalidOperationException("Native confirmation no longer reads its restartArea choice");
                }
                var binding = new Binding(key, SettingsRoles.Contains(key) ? SettingsAction : Roles.GetValueOrDefault(key), owner, restart);
                if (bindings.TryGetValue(callback, out var prior) && prior != binding)
                    throw new InvalidOperationException("Native callback has conflicting menu meanings: " + key);
                bindings[callback] = binding;
                found.Add(key);
            }
            key = null;
            callback = null;
        }
        if (giveUp && confirmations != 2)
            throw new InvalidOperationException("Native GiveUp confirmation layout changed");
    }

    private static FieldInfo[]? FindOwner(Type type, HashSet<Type> seen) {
        if (typeof(Monocle.Scene).IsAssignableFrom(type)) return Array.Empty<FieldInfo>();
        if (!seen.Add(type)) return null;
        foreach (var field in type.GetFields(All)) {
            if (field.IsStatic || field.FieldType.Assembly != typeof(Level).Assembly) continue;
            if (field.FieldType == typeof(Level) || field.FieldType == typeof(IntroVignette)) return new[] { field };
            if (field.FieldType.IsNested && field.FieldType.IsDefined(typeof(System.Runtime.CompilerServices.CompilerGeneratedAttribute))) {
                var tail = FindOwner(field.FieldType, seen);
                if (tail != null) return new[] { field }.Concat(tail).ToArray();
            }
        }
        return null;
    }

    private static Binding? Recognize(TextMenu.Item item) {
        if (!identitiesReady || item.GetType() != typeof(TextMenu.Button) || item.OnPressed == null) return null;
        Delegate[] callbacks = item.OnPressed.GetInvocationList();
        if (callbacks.Length != 1 || callbacks[0].Method is not MethodInfo method || !bindings.TryGetValue(method, out var binding)) return null;
        return HasCurrentOwner(callbacks[0], binding) ? binding : null;
    }

    private static bool HasCurrentOwner(Delegate callback, Binding binding) {
        object? owner = callback.Target;
        foreach (var field in binding.Owner) owner = owner == null ? null : field.GetValue(owner);
        return ReferenceEquals(owner, Monocle.Engine.Scene);
    }

    internal static MethodInfo? NativeRetryCallback =>
        bindings.FirstOrDefault(pair => pair.Value.Key == "menu_pause_retry").Key;

    // Invoked at the native Retry registration site in Level.orig_Pause. IL hooks
    // can decorate its callback before Pressed installs it. Remember that exact
    // callback, so later replacement or an added handler cannot gain this role.
    internal static void RegisterNativeRetry(TextMenu.Item item, Level level, object nativeTarget) {
        if (item.GetType() == typeof(TextMenu.Button) && item.OnPressed is { } callback &&
                callback.GetInvocationList().Length == 1)
            registeredRetries.AddOrUpdate(item, new(level, level.Session, callback, nativeTarget));
    }

    // Follow one captured continuation per decorator, with no calls into mod
    // code. A callback substituted at Pressed must still lead back to this
    // button's original native delegate target.
    private static bool ReachesNativeRetry(Action callback, object nativeTarget) {
        if (NativeRetryCallback is not { } method || !bindings.TryGetValue(method, out var native)) return false;
        for (int depth = 0; depth < 32; depth++) {
            if (callback.GetInvocationList().Length != 1) return false;
            if (callback.Method == method)
                return ReferenceEquals(callback.Target, nativeTarget) && HasCurrentOwner(callback, native);
            if (callback.Target is not { } closure) return false;

            Action? continuation = null;
            FieldInfo? continuationField = null;
            foreach (var field in closure.GetType().GetFields(BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic)) {
                if (!typeof(Delegate).IsAssignableFrom(field.FieldType) || field.GetValue(closure) is not Delegate captured)
                    continue;
                if (continuation != null || captured is not Action next) return false;
                continuation = next;
                continuationField = field;
            }
            if (continuation == null || !CallsCapturedRetry(callback.Method, continuationField!)) return false;
            callback = continuation;
        }
        return false;
    }

    private static bool CallsCapturedRetry(MethodInfo wrapper, FieldInfo continuation) {
        if (wrapper.IsStatic || wrapper.DeclaringType?.IsValueType != false) return false;
        try {
            using var body = new DynamicMethodDefinition(wrapper);
            var code = body.Definition.Body;
            if (code.HasExceptionHandlers) return false;
            Instruction? load = null;
            foreach (var instruction in code.Instructions) {
                // The delegate receiver must stay the same throughout the wrapper.
                if (instruction.OpCode.Code is Code.Starg or Code.Starg_S or Code.Ldarga or Code.Ldarga_S) return false;
                if (instruction.Operand is not FieldReference field ||
                        field.Name != continuation.Name || field.ResolveReflection() != continuation) continue;
                if (instruction.OpCode != OpCodes.Ldfld || load != null) return false;
                load = instruction;
            }
            var receiver = load?.Previous;
            while (receiver != null && receiver.OpCode == OpCodes.Nop) receiver = receiver.Previous;
            if (receiver?.OpCode != OpCodes.Ldarg_0) return false;
            var call = load?.Next;
            while (call != null && call.OpCode == OpCodes.Nop) call = call.Next;
            return call?.OpCode == OpCodes.Callvirt && call.Operand is MethodReference invoke &&
                invoke.Name == nameof(Action.Invoke) && invoke.DeclaringType.FullName == typeof(Action).FullName &&
                HasSingleForwardingPath(code.Instructions, receiver, call);
        } catch (Exception) {
            // An opaque or rewritten callback has no native retry identity.
            return false;
        }
    }

    // Read this's field and invoke it as one instruction sequence. Branches may
    // surround incidental work, but cannot inject a different receiver/delegate,
    // bypass the sequence on a normal return, or revisit it.
    private static bool HasSingleForwardingPath(IList<Instruction> instructions, Instruction receiver, Instruction call) {
        int start = instructions.IndexOf(receiver);
        int end = instructions.IndexOf(call);
        bool returnsAfterCall = false;
        for (int i = 0; i < instructions.Count; i++) {
            var instruction = instructions[i];
            if (instruction.OpCode == OpCodes.Jmp) return false;
            if (instruction.OpCode == OpCodes.Ret) {
                if (i < end) return false;
                returnsAfterCall = true;
            }
            var targets = instruction.Operand switch {
                Instruction target => new[] { target },
                Instruction[] branches => branches,
                _ => Array.Empty<Instruction>(),
            };
            foreach (var target in targets) {
                int destination = instructions.IndexOf(target);
                if (destination < 0 || (destination > start && destination <= end) ||
                        (i < start && destination > end) || (i > end && destination <= end)) return false;
            }
        }
        return returnsAfterCall;
    }

    public static bool IsSafe(TextMenu.Item item) =>
        Recognize(item) is { Action: null, RestartArea: null } ||
        registeredRetries.TryGetValue(item, out var retry) &&
        ReferenceEquals(Monocle.Engine.Scene, retry.Level) &&
        ReferenceEquals(retry.Level.Session, retry.Session) &&
        ReferenceEquals(item.OnPressed, retry.Callback) &&
        ReachesNativeRetry(retry.Callback, retry.NativeTarget);
    public static string? LabelOf(TextMenu.Item item) => item is TextMenu.Button button ? button.Label : item.SearchLabel();
    public static string? ActionOf(TextMenu.Item item) {
        Binding? binding = Recognize(item);
        if (binding?.RestartArea is { } restart)
            return (bool)restart.GetValue(item.OnPressed.Target)! ? "restart_chapter" : "return_to_map";
        return binding?.Action;
    }
}
