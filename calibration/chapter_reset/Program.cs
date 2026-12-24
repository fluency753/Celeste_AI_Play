using System.Reflection;
using System.IO.Compression;
using System.Runtime.CompilerServices;
using System.Runtime.Loader;
using Celeste;
using Celeste.Mod;
using CelesteAI.Bridge;
using Monocle;
using Mono.Cecil.Cil;
using MonoMod.RuntimeDetour;
using MonoMod.Cil;
using Bridge = CelesteAI.Bridge.Bridge;

var flags = BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Static | BindingFlags.Instance;
AssemblyLoadContext.Default.Resolving += (_, name) => {
    var path = Path.Combine(args[0], name.Name + ".dll");
    return File.Exists(path) ? AssemblyLoadContext.Default.LoadFromAssemblyPath(Path.GetFullPath(path)) : null;
};
void Check(bool value, string message) { if (!value) throw new Exception(message); }
// No game process or save is touched. Use real menus, virtual buttons, production
// IL injection and StepJob; only button effects are counters instead of exits.
var engine = (Engine)RuntimeHelpers.GetUninitializedObject(typeof(Engine));
typeof(Engine).GetProperty("Instance", flags)!.SetValue(null, engine);
typeof(Engine).GetField("scene", flags)!.SetValue(engine, RuntimeHelpers.GetUninitializedObject(typeof(Scene)));
Dialog.Language = new Language();
Dialog.FallbackLanguage = Dialog.Language;
string[] ids = { "menu_pause_resume", "menu_pause_retry", "menu_pause_skip_cutscene", "intro_vignette_resume",
    "intro_vignette_skip", "menu_restart_cancel", "menu_return_cancel", "menu_pause_return", "menu_pause_savequit",
    "intro_vignette_quit", "menu_return_continue", "menu_pause_restartarea", "menu_restart_continue", "menu_return_title", "menu_restart_title" };
foreach (string id in ids) {
    Dialog.Language.Dialog[id.ToUpperInvariant()] = id;
    Dialog.Language.Cleaned[id.ToUpperInvariant()] = id;
}
MInput.Initialize(); MInput.Active = true; MInput.Disabled = false;
MInput.ControllerHasFocus = true; MInput.GamePads[0].Attached = true;
var settings = (Settings)RuntimeHelpers.GetUninitializedObject(typeof(Settings));
Settings.Instance = settings;
InputInjector.ConfigureBindings(settings);
Input.MenuConfirm = new VirtualButton(settings.Confirm, 0, 0, .2f);
Input.MenuCancel = new VirtualButton(settings.Cancel, 0, 0, .2f);
Input.MenuJournal = new VirtualButton(settings.Journal, 0, 0, .2f);
Input.Pause = new VirtualButton(settings.Pause, 0, 0, .2f);
Input.ESC = new VirtualButton(0);
// Native menu vertical axis is configured from the same synthetic gamepad.
Input.MenuUp = new VirtualButton(0);
Input.MenuUp.Nodes.Add(new VirtualButton.PadDPadUp(0));
Input.MenuDown = new VirtualButton(0);
Input.MenuDown.Nodes.Add(new VirtualButton.PadDPadDown(0));
Input.MenuLeft = new VirtualButton(0);
Input.MenuLeft.Nodes.Add(new VirtualButton.PadDPadLeft(0));
Input.MenuRight = new VirtualButton(0);
Input.MenuRight.Nodes.Add(new VirtualButton.PadDPadRight(0));
var manipulator = (ILContext.Manipulator)typeof(Hooks).GetMethod("ILMenuConfirmation", flags)!
    .CreateDelegate(typeof(ILContext.Manipulator));
Check(ChapterResetGuard.Initialize(), "Native callback identity initialization failed");
// A method without the confirmation dispatch (a game/Everest update, or another mod rewriting orig_Update): the
// manipulator must not throw — that would abort the bridge's Load and every other hook with it — and must report
// the guard unavailable (hello then reports action_policy=0 and the controller refuses to start).
using (var probe = new ILHook(typeof(TextMenu.Item).GetMethod("ConfirmPressed", flags)!, manipulator)) {
    Check(!ChapterResetGuard.Available, "Guard reported available without its injection point");
}
using var hook = new ILHook(typeof(TextMenu).GetMethod("orig_Update", flags)!, manipulator);
using var silence = new Hook(typeof(Audio).GetMethod("Play", new[] { typeof(string) })!,
    (Func<string, FMOD.Studio.EventInstance>)(_ => null!));
using var noFontLayout = new Hook(typeof(TextMenu).GetMethod("RecalculateSize", flags)!, (Action<TextMenu>)(_ => { }));
Check(ChapterResetGuard.Available, "Production menu hook did not install");
int confirmed = 0, pressed = 0;
var nativeCallbacks = new Dictionary<string, (MethodInfo Method, object Binding)>();
foreach (System.Collections.DictionaryEntry pair in (System.Collections.IDictionary)typeof(ChapterResetGuard).GetField("bindings", flags)!.GetValue(null)!) {
    object binding = pair.Value!;
    nativeCallbacks.Add((string)binding.GetType().GetProperty("Key")!.GetValue(binding)!, ((MethodInfo)pair.Key, binding));
}
// Replace only the external effects of actual native callbacks; dispatch and
// callback identity/owner recognition remain production code.
var callbackEffects = nativeCallbacks.Values.Select(value => new Hook(value.Method,
    (Action<object>)(_ => { pressed++; confirmed++; }))).ToList();
Tags.PauseUpdate = new BitTag("pause");
Tags.HUD = new BitTag("hud");
Action NativeCallback(string key) {
    if (key == "menu_return_continue") key = "menu_restart_continue";
    if (key == "menu_return_cancel") key = "menu_restart_cancel";
    var (method, binding) = nativeCallbacks[key];
    FieldInfo[] owner = (FieldInfo[])binding.GetType().GetProperty("Owner")!.GetValue(binding)!;
    object target = owner.Length == 0 ? Engine.Scene : RuntimeHelpers.GetUninitializedObject(method.DeclaringType!);
    object current = target;
    for (int i = 0; i < owner.Length; i++) {
        object child = i == owner.Length - 1 ? Engine.Scene : RuntimeHelpers.GetUninitializedObject(owner[i].FieldType);
        owner[i].SetValue(current, child);
        current = child;
    }
    return (Action)method.CreateDelegate(typeof(Action), target);
}
TextMenu Menu(params string[] labels) {
    var menu = new TextMenu { Focused = true, AutoScroll = false };
    foreach (var label in labels) {
        bool intro = label.StartsWith("intro_");
        if (intro && Engine.Scene is not IntroVignette) Scene((IntroVignette)RuntimeHelpers.GetUninitializedObject(typeof(IntroVignette)));
        if (label.StartsWith("menu_") && Engine.Scene is not Celeste.Level) Scene(Level());
        var button = new TextMenu.Button(Dialog.Has(label) ? Dialog.Clean(label) : label);
        string key = label == "menu_return_continue" ? "menu_restart_continue" : label == "menu_return_cancel" ? "menu_restart_cancel" : label;
        if (nativeCallbacks.TryGetValue(key, out var info)) {
            button.OnPressed = NativeCallback(label);
            if (info.Binding.GetType().GetProperty("RestartArea")!.GetValue(info.Binding) is FieldInfo restart)
                restart.SetValue(button.OnPressed.Target, label == "menu_restart_continue");
        } else button.OnPressed = () => { pressed++; confirmed++; };
        button.Container = menu;
        button.SelectWiggler = Wiggler.Create(.1f, 1);
        menu.Items.Add(button);
    }
    menu.Selection = 0;
    return menu;
}
StepJob Job(bool allow = false, bool exit = false, ActionPermissions? permissions = null, MapEntryGuard? entry = null,
        bool nativeAreaEntry = false, bool settingsMenus = true) {
    var job = new StepJob(1, new() { InputFrame.Neutral, InputFrame.Neutral }, Array.Empty<string>(), 1,
        false, "level", new SnapshotOptions(), false,
        actionPolicy: new ActionPolicy(permissions ?? new(allow, allow, allow), entry, exit, settingsMenus), nativeAreaEntry: nativeAreaEntry);
    typeof(Bridge).GetField("job", flags)!.SetValue(null, job);
    return job;
}
void Feed(string keys, bool tas = false) => InputInjector.Feed(tas ? InputFrame.ParseTas(keys) : InputFrame.Parse(keys));
void Scene(Scene scene) => typeof(Engine).GetField("scene", flags)!.SetValue(engine, scene);
Level Level(Session? session = null) {
    var level = (Level)RuntimeHelpers.GetUninitializedObject(typeof(Level));
    level.Session = session ?? (Session)RuntimeHelpers.GetUninitializedObject(typeof(Session));
    level.Paused = true;
    var tracker = (Tracker)RuntimeHelpers.GetUninitializedObject(typeof(Tracker));
    tracker.Entities = new() { [typeof(Player)] = new() };
    typeof(Scene).GetField("<Tracker>k__BackingField", flags)!.SetValue(level, tracker);
    typeof(Scene).GetField("<Entities>k__BackingField", flags)!.SetValue(level, new EntityList(level));
    return level;
}
foreach (string yes in new[] { "是", "Yes" }) {
    foreach (string key in new[] { "menu_restart_continue", "menu_return_continue" }) {
        Dialog.Language.Dialog[key.ToUpperInvariant()] = yes;
        Dialog.Language.Cleaned[key.ToUpperInvariant()] = yes;
    }
    foreach (bool restart in new[] { false, true }) {
        for (int mask = 0; mask < 8; mask++) {
            var level = Level(); Scene(level);
            typeof(Level).GetMethod("GiveUp", flags)!.Invoke(level, new object[] { 0, restart, false, false });
            var confirmation = level.Entities.ToAdd.OfType<TextMenu>().Single();
            Check(((TextMenu.Button)confirmation.Items[1]).Label == yes, "Native confirmation did not use shared real translation");
            Check(ChapterResetGuard.ActionOf(confirmation.Items[1]) == (restart ? "restart_chapter" : "return_to_map"),
                "Actual native GiveUp callback was misclassified");
            Check(ChapterResetGuard.IsSafe(confirmation.Items[2]), "Actual native GiveUp cancel was not safe");
            var permissions = new ActionPermissions((mask & 1) != 0, (mask & 2) != 0, (mask & 4) != 0);
            Feed(""); var job = Job(permissions: permissions); int before = pressed;
            Feed("C"); confirmation.orig_Update();
            bool allowed = restart ? permissions.RestartChapter : permissions.ReturnToMap;
            Check((pressed == before + 1) == allowed && (job.StopReason == null) == allowed,
                "Shared confirmation translation coupled independent action permissions");
            // Existing native menus survive registry reconstruction after reload.
            Check(ChapterResetGuard.Initialize() && ChapterResetGuard.ActionOf(confirmation.Items[1]) ==
                (restart ? "restart_chapter" : "return_to_map"), "Existing native menu identity lost after reinitialize");
        }
    }
}
Console.WriteLine("PASS: actual native GiveUp menus share Chinese/English Yes but preserve independent restart/return permissions and survive identity reconstruction");
var actualIntro = (IntroVignette)RuntimeHelpers.GetUninitializedObject(typeof(IntroVignette));
typeof(Scene).GetField("<Entities>k__BackingField", flags)!.SetValue(actualIntro, new EntityList(actualIntro));
Scene(actualIntro);
actualIntro.OpenMenu();
var actualIntroMenu = (TextMenu)typeof(IntroVignette).GetField("menu", flags)!.GetValue(actualIntro)!;
Check(ChapterResetGuard.IsSafe(actualIntroMenu.Items[0]) && ChapterResetGuard.IsSafe(actualIntroMenu.Items[1]) &&
    ChapterResetGuard.ActionOf(actualIntroMenu.Items[2]) == "return_to_map", "Actual IntroVignette construction identity is wrong");
Check(ChapterResetGuard.Initialize() && ChapterResetGuard.ActionOf(actualIntroMenu.Items[2]) == "return_to_map",
    "Preserved actual intro menu identity was lost on reload");
Check(!Job().AllowMenuConfirmation(actualIntroMenu.Items[2]) &&
    Job(permissions: new(false, true, false)).AllowMenuConfirmation(actualIntroMenu.Items[2]),
    "Actual intro return permission is coupled to restart/save permission");
Console.WriteLine("PASS: actual native IntroVignette menu construction and preserved menu re-identification retain safe callbacks and independent return permission");
foreach (string dangerous in new[] { "menu_pause_restartarea", "menu_restart_continue", "menu_pause_return", "menu_return_continue", "menu_pause_savequit", "intro_vignette_quit" }) {
    foreach (bool tas in new[] { false, true }) {
        Feed("", tas); var menu = Menu(dangerous); var job = Job();
        int before = pressed; job.NextInput(); Feed(tas ? "J" : "C", tas); menu.orig_Update(); job.AfterFrame(1);
        Check(pressed == before && confirmed == before, $"Dangerous {dangerous} callback executed");
        Check(job.StopReason == "chapter_reset_blocked", "Missing blocked result");
        using var buffer = new MemoryStream();
        using (var writer = new System.Text.Json.Utf8JsonWriter(buffer)) {
            writer.WriteStartObject(); job.WriteResult(writer); writer.WriteEndObject();
        }
        using var result = System.Text.Json.JsonDocument.Parse(buffer.ToArray());
        Check(result.RootElement.GetProperty("consumed").GetInt32() == 1, "Blocked frame accounting wrong");
        Check(result.RootElement.GetProperty("planned").GetInt32() == 2 && job.Finished, "Remaining plan not stopped");
    }
}
foreach (var (keys, tas) in new[] { ("J", false), ("Q", true), ("K", true) }) {
    Feed("", tas); var menu = Menu("menu_pause_restartarea"); var job = Job(); int before = pressed;
    Feed(keys, tas); menu.orig_Update();
    Check(pressed == before && job.StopReason == null, "Non-confirm/room-retry input was blocked");
}
foreach (string safe in new[] { "menu_pause_resume", "menu_pause_retry", "menu_pause_skip_cutscene", "menu_restart_cancel", "menu_return_cancel" }) {
    Feed(""); var menu = Menu(safe); var job = Job(); int before = pressed;
    Feed("C"); menu.orig_Update();
    Check(pressed == before + 1 && confirmed == pressed && job.StopReason == null, "Safe confirmation blocked: " + safe);
}
var nativePause = typeof(Level).GetMethod("orig_Pause", flags)!;
var registerRetry = (ILContext.Manipulator)typeof(Hooks).GetMethod("ILRetryRegistration", flags)!
    .CreateDelegate(typeof(ILContext.Manipulator));
var retryMethod = nativeCallbacks["menu_pause_retry"].Method;
var previousSaveForRetry = SaveData.Instance;
var previousAreasForRetry = AreaData.Areas;
AreaData.Areas = new() { new AreaData { ID = 0, SID = "test/retry" } };
SaveData.Instance = (SaveData)RuntimeHelpers.GetUninitializedObject(typeof(SaveData));
typeof(SaveData).GetField("_cached_Areas_Safe", flags)!.SetValue(SaveData.Instance, new List<AreaStats> { new(0) });
TextMenu PauseWithRetry(bool canRetry = true) {
    var level = Level();
    level.CanRetry = canRetry;
    Scene(level);
    nativePause.Invoke(level, new object[] { 0, false, false });
    var menu = level.Entities.ToAdd.OfType<TextMenu>().Single();
    menu.Focused = true;
    menu.AutoScroll = false;
    return menu;
}
int RetryIndex(TextMenu menu) => menu.Items.FindIndex(item => item is TextMenu.Button button && button.Label == "menu_pause_retry");
void ConfirmRetry(TextMenu menu, bool allowed, string context, bool direction = false) {
    Feed("");
    menu.Selection = RetryIndex(menu) - (direction ? 1 : 0);
    var job = Job(permissions: new(true, true, false));
    int before = pressed;
    Feed(direction ? "D,C" : "C");
    menu.orig_Update();
    Check(pressed == before + (allowed ? 1 : 0) && (job.StopReason == null) == allowed, context);
}
var decoratorCalls = new List<int>();
ILContext.Manipulator DecorateRetry(Func<Action, Action> wrap) => il => {
    var cursor = new ILCursor(il);
    Check(cursor.TryGotoNext(MoveType.After,
        ins => ins.OpCode == OpCodes.Ldftn && ins.Operand is Mono.Cecil.MethodReference method && method.Name == retryMethod.Name,
        ins => ins.MatchNewobj<Action>()), "Test decorator could not locate the native Retry callback");
    cursor.EmitDelegate(wrap);
};
ILContext.Manipulator TraceRetry(int id) => DecorateRetry(native => () => {
    if (id > 0) decoratorCalls.Add(id);
    native();
});
foreach (bool registerFirst in new[] { true, false }) {
    using var first = new ILHook(nativePause, registerFirst ? registerRetry : TraceRetry(1));
    using var second = new ILHook(nativePause, TraceRetry(2));
    using var third = new ILHook(nativePause, registerFirst ? TraceRetry(1) : registerRetry);
    var menu = PauseWithRetry();
    decoratorCalls.Clear();
    ConfirmRetry(menu, true, "Two decorated callbacks blocked at the real native Retry item", direction: true);
    Check(decoratorCalls.Order().SequenceEqual(new[] { 1, 2 }), "Stacked Mod decorators must both execute exactly once");

    menu = PauseWithRetry();
    Action recorded = menu.Items[RetryIndex(menu)].OnPressed;
    menu.Items[RetryIndex(menu)].OnPressed += () => throw new Exception("Late appended callback executed");
    ConfirmRetry(menu, false, "A changed delegate retained the original item's retry identity");
    menu.Items[RetryIndex(menu)].OnPressed = () => throw new Exception("Late replacement executed");
    ConfirmRetry(menu, false, "A replaced delegate inherited the original item's retry identity");
    var fake = Menu("menu_pause_retry");
    fake.Items[0].OnPressed = recorded;
    ConfirmRetry(fake, false, "A different item borrowed the original item's retry identity");

    menu = PauseWithRetry();
    ((Level)Engine.Scene).Session = (Session)RuntimeHelpers.GetUninitializedObject(typeof(Session));
    ConfirmRetry(menu, false, "Retry button retained authority after its level's Session changed");
    menu = PauseWithRetry();
    Scene(Level(((Level)Engine.Scene).Session));
    ConfirmRetry(menu, false, "Retry button retained authority in a different Level with the same Session");
    menu = PauseWithRetry(canRetry: false);
    Check(menu.Items[RetryIndex(menu)].Disabled, "Game-disabled Retry changed state");
}
using (var registration = new ILHook(nativePause, registerRetry)) {
    using (var replacement = new ILHook(nativePause, DecorateRetry(_ => () => throw new Exception("Replacement ran"))))
        ConfirmRetry(PauseWithRetry(), false, "A Mod replaced the native Retry before Pressed");

    Scene(Level());
    var foreign = NativeCallback("menu_pause_retry");
    using (var replacement = new ILHook(nativePause, DecorateRetry(_ => () => foreign())))
        ConfirmRetry(PauseWithRetry(), false, "A Mod supplied a Retry continuation for another menu");

    static Action Compose(Action first, Action second) => () => { first(); second(); };
    using (var additional = new ILHook(nativePause, DecorateRetry(native => Compose(native, foreign))))
        ConfirmRetry(PauseWithRetry(), false, "A decorator with two captured continuations was not rejected");

    using (var retained = new ILHook(nativePause, DecorateRetry(native => () => GC.KeepAlive(native))))
        ConfirmRetry(PauseWithRetry(), false, "Retaining the original delegate without forwarding gained Retry identity");
    using (var repeated = new ILHook(nativePause, DecorateRetry(native => () => { native(); native(); })))
        ConfirmRetry(PauseWithRetry(), false, "A decorator with two native Retry calls was not rejected");
    var otherReceiver = new RetryReceiver(() => throw new Exception("Unverified receiver ran"));
    using (var swapped = new ILHook(nativePause, DecorateRetry(native => new RetryReceiver(native, otherReceiver).Invoke)))
        ConfirmRetry(PauseWithRetry(), false, "A decorator called the continuation field of another receiver");
    using (var merged = new ILHook(nativePause, DecorateRetry(native => new RetryReceiver(native, otherReceiver).InvokeMerged)))
        ConfirmRetry(PauseWithRetry(), false, "A branch supplied another receiver to the continuation field read");
    bool skipForwarding = true;
    using (var skipped = new ILHook(nativePause, DecorateRetry(native => () => { if (!skipForwarding) native(); })))
        ConfirmRetry(PauseWithRetry(), false, "A decorator allowed a normal return without invoking Retry");
    int repeatForwarding = 2;
    using (var looped = new ILHook(nativePause, DecorateRetry(native => () => {
        for (int i = 0; i < repeatForwarding; i++) native();
    })))
        ConfirmRetry(PauseWithRetry(), false, "A decorator reached the same forwarding call twice through a loop");
    using (var mutated = new ILHook(nativePause, DecorateRetry(native => new MutatingRetryReceiver(native).Invoke)))
        ConfirmRetry(PauseWithRetry(), false, "A decorator reassigned its captured callback before forwarding");
    var valueReplacement = new ValueRetryReceiver(() => throw new Exception("Replacement value receiver ran"));
    using (var boxed = new ILHook(nativePause, DecorateRetry(native => new ValueRetryReceiver(native, [valueReplacement]).Invoke)))
        ConfirmRetry(PauseWithRetry(), false, "A value-type decorator replaced its receiver before forwarding");

    Action? originalRetry = null;
    using var captured = new ILHook(nativePause, DecorateRetry(native => {
        originalRetry = native;
        return () => native();
    }));
    var rebound = PauseWithRetry();
    object ownerTarget = originalRetry!.Target!;
    var binding = nativeCallbacks["menu_pause_retry"].Binding;
    var ownerFields = (FieldInfo[])binding.GetType().GetProperty("Owner")!.GetValue(binding)!;
    foreach (var field in ownerFields.SkipLast(1)) ownerTarget = field.GetValue(ownerTarget)!;
    ownerFields[^1].SetValue(ownerTarget, Level(((Level)Engine.Scene).Session));
    ConfirmRetry(rebound, false, "A wrapper retained Retry identity after its original native callback was rebound");
}
Console.WriteLine("PASS: real native pause menus retain two stacked retry decorators in both hook orders, with exact item, delegate, Level and Session");

if (args.Length > 1 && !args[1].StartsWith("--")) {
    using var zip = ZipFile.OpenRead(args[1]);
    using var source = zip.GetEntry("dll/VivHelper.dll")!.Open();
    using var dll = new MemoryStream();
    source.CopyTo(dll);
    dll.Position = 0;
    var assembly = AssemblyLoadContext.Default.LoadFromStream(dll);
    var moduleType = assembly.GetType("VivHelper.VivHelperModule", throwOnError: true)!;
    var module = (EverestModule)RuntimeHelpers.GetUninitializedObject(moduleType);
    var session = RuntimeHelpers.GetUninitializedObject(assembly.GetType("VivHelper.VivHelperModuleSession", throwOnError: true)!);
    typeof(EverestModule).GetProperty("_Session", flags)!.SetValue(module, session);
    moduleType.GetField("Instance", flags)!.SetValue(null, module);
    var modHook = (ILContext.Manipulator)assembly.GetType("VivHelper.Entities.SpawnPointHooks", throwOnError: true)!
        .GetMethod("Level_OrigPauseHook", flags)!.CreateDelegate(typeof(ILContext.Manipulator));
    using var viv = new ILHook(nativePause, modHook);
    ConfirmRetry(PauseWithRetry(), false, "The real VivHelper hook should reproduce the unregistered retry misclassification");
    using var registration = new ILHook(nativePause, registerRetry);
    ConfirmRetry(PauseWithRetry(), true, "The installed VivHelper IL hook blocked the real Retry menu");
    Check((bool)session.GetType().GetProperty("PausedRetryCheck", flags)!.GetValue(session)!,
        "The installed VivHelper callback did not retain its pre-retry effect");
    Console.WriteLine("PASS: installed VivHelper IL hook retains its flag and executes the native Retry callback");
}
int collabIndex = Array.IndexOf(args, "--collab");
if (collabIndex >= 0) {
    // The installed Collab Utils 2 builds its own menus here, so the bridge's callback table is compared with the
    // real compiler-generated names instead of a copy of them.
    using var zip = ZipFile.OpenRead(args[collabIndex + 1]);
    using var manifest = new StreamReader(zip.GetEntry("everest.yaml")!.Open());
    var release = Version.Parse(System.Text.RegularExpressions.Regex.Match(manifest.ReadToEnd(), @"Version:\s*([\d.]+)").Groups[1].Value);
    using var source = zip.GetEntry("bin/CollabUtils2.dll")!.Open();
    using var dll = new MemoryStream();
    source.CopyTo(dll);
    dll.Position = 0;
    var assembly = AssemblyLoadContext.Default.LoadFromStream(dll);
    object Part(string name) => Activator.CreateInstance(assembly.GetType("Celeste.Mod.CollabUtils2." + name, throwOnError: true)!)!;
    var moduleType = assembly.GetType("Celeste.Mod.CollabUtils2.CollabModule", throwOnError: true)!;
    var module = (EverestModule)RuntimeHelpers.GetUninitializedObject(moduleType);
    module.Metadata = new EverestModuleMetadata { Name = "CollabUtils2", Version = release };
    var session = Part("CollabSession");
    typeof(EverestModule).GetProperty("_Session", flags)!.SetValue(module, session);
    typeof(EverestModule).GetProperty("_Settings", flags)!.SetValue(module, Part("CollabSettings"));
    moduleType.GetField("Instance", flags)!.SetValue(null, module);
    var modules = (List<EverestModule>)typeof(Everest).GetField("_Modules", flags)!.GetValue(null)!;
    modules.Add(module);
    const string Lobby = "test/lobby";
    AreaData.Areas.Add(new AreaData { ID = AreaData.Areas.Count, SID = Lobby });
    session.GetType().GetProperty("LobbySID")!.SetValue(session, Lobby);
    string Key(string id) => Dialog.Language.Dialog[id.ToUpperInvariant()] = Dialog.Language.Cleaned[id.ToUpperInvariant()] = id;
    string back = Key("collabutils2_returntolobby"), save = Key("collabutils2_returntolobby_confirm_save"),
        leave = Key("collabutils2_returntolobby_confirm_donotsave"), cancel = Key("collabutils2_returntolobby_confirm_cancel"),
        plainLeave = Key("menu_return_continue"), plainCancel = Key("menu_return_cancel");
    var helper = assembly.GetType("Celeste.Mod.CollabUtils2.UI.ReturnToLobbyHelper", throwOnError: true)!;
    void Admit(string sid) => MapTaskBoundary.Bind(System.Text.Json.JsonSerializer.SerializeToElement(
        new { owner = "lobby-menu", slot = 0, maps = new[] { new { sid, mode = 0 } } }));
    TextMenu.Button[] Confirmation(bool canSave) {
        session.GetType().GetProperty("SaveAndReturnToLobbyAllowed")!.SetValue(session, canSave);
        var level = Level();
        Scene(level);
        helper.GetMethod("openReturnToLobbyConfirmMenu", flags)!.Invoke(null, new object[] { level, 0 });
        return level.Entities.ToAdd.OfType<TextMenu>().Single().Items.OfType<TextMenu.Button>().ToArray();
    }
    string? Rule(TextMenu.Item item, ActionPermissions permissions) =>
        new ActionPolicy(permissions, settingsMenus: false).CheckMenu(item)?.RuleId;
    ActionPermissions none = new(), task = new(true, true, false), saving = new(false, false, true);
    try {
        Admit(Lobby);
        var withSave = Confirmation(canSave: true);
        Check(withSave.Select(item => item.Label).SequenceEqual(new[] { save, leave, cancel }), "Collab Utils 2 changed its return-to-lobby confirmation");
        Check(Rule(withSave[0], task) == "permission.save_quit" && Rule(withSave[0], saving) == null, "Saving before the lobby return does not follow save_quit");
        Check(Rule(withSave[1], task) == null && Rule(withSave[1], none) == "permission.return_to_map"
            && Rule(withSave[1], saving) == "permission.return_to_map", "Leaving without saving does not follow return_to_map");
        Check(Rule(withSave[2], none) == null, "Cancelling the lobby return was blocked");
        var plain = Confirmation(canSave: false);
        Check(plain.Select(item => item.Label).SequenceEqual(new[] { plainLeave, plainCancel }), "Collab Utils 2 changed its confirmation without saving");
        Check(Rule(plain[0], task) == null && Rule(plain[0], none) == "permission.return_to_map" && Rule(plain[1], none) == null,
            "The confirmation without saving is misclassified");

        var paused = Level();
        Scene(paused);
        var pauseMenu = Menu("menu_pause_return");
        helper.GetMethod("onCreatePauseMenuButtons", flags)!.Invoke(null, new object[] { paused, pauseMenu, false });
        var entry = pauseMenu.Items.OfType<TextMenu.Button>().Single();
        Check(entry.Label == back && Rule(entry, task) == null && Rule(entry, none) == "permission.return_to_map",
            "The pause menu's return-to-lobby button does not follow return_to_map");

        Admit("test/elsewhere");
        Check(Rule(Confirmation(canSave: true)[1], task) == "map_task.lobby_return", "A lobby outside the map task scope was admitted");

        // The in-lobby chapter panel and journal are reached through this private field.
        var host = assembly.GetType("Celeste.Mod.CollabUtils2.UI.InGameOverworldHelper", throwOnError: true)!.GetField("overworldWrapper", flags)!;
        var shown = RuntimeHelpers.GetUninitializedObject(typeof(Celeste.Mod.Entities.SceneWrappingEntity<Overworld>));
        host.SetValue(null, shown);
        Check(ReferenceEquals(typeof(CampaignMods).GetMethod("LobbyOverworld", flags)!.Invoke(null, null), shown),
            "The bridge cannot find this release's in-lobby chapter panel");
        host.SetValue(null, null);
    } finally {
        MapTaskBoundary.Clear();
        modules.Remove(module);
        AreaData.Areas.RemoveAt(AreaData.Areas.Count - 1);
    }
    Console.WriteLine($"PASS: installed Collab Utils 2 {release}: return-to-lobby menus map save, leave and cancel to their own permissions and keep the map scope; its in-lobby chapter panel is found");
}
int sjHintIndex = Array.IndexOf(args, "--sj-hint");
if (sjHintIndex >= 0) {
    using var pauseAudio = new Hook(typeof(Audio).GetMethod("CreateSnapshot", new[] { typeof(string), typeof(bool) })!,
        (Func<string, bool, FMOD.Studio.EventInstance>)((_, _) => null!));
    var assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(Path.GetFullPath(args[sjHintIndex + 1]));
    var module = (EverestModule)RuntimeHelpers.GetUninitializedObject(
        assembly.GetType("Celeste.Mod.StrawberryJam2021.StrawberryJam2021Module", throwOnError: true)!);
    module.Metadata = new EverestModuleMetadata { Name = "StrawberryJam2021", Version = new(1, 0, 13) };
    var modules = (List<EverestModule>)typeof(Everest).GetField("_Modules", flags)!.GetValue(null)!;
    var controllerType = assembly.GetType("Celeste.Mod.StrawberryJam2021.Entities.HintController", throwOnError: true)!;
    var addHint = (Everest.Events.Level.CreatePauseMenuButtonsHandler)controllerType
        .GetMethod("Level_OnCreatePauseMenuButtons", flags)!.CreateDelegate(typeof(Everest.Events.Level.CreatePauseMenuButtonsHandler));
    string hintKey = "StrawberryJam2021_Menu_Hint".ToUpperInvariant();
    Dialog.Language.Cleaned[hintKey] = Dialog.Language.Dialog[hintKey] = "提示";
    typeof(Tracker).GetProperty("TrackedComponentTypes", flags)!.SetValue(null, new Dictionary<Type, List<Type>>());
    var level = Level();
    typeof(Session).GetField("Flags", flags)!.SetValue(level.Session, new HashSet<string>());
    level.Session.Level = "hint-test";
    level.CanRetry = true;
    Scene(level);
    var sceneProperty = typeof(Entity).GetProperty("Scene", flags)!;
    void AddHintFixtureEntity(Entity entity) {
        sceneProperty.SetValue(entity, level);
        level.Entities.entities.Add(entity);
        level.Entities.current.Add(entity);
    }
    TextMenu OpenHintTestMenu() {
        level.Pause();
        var current = level.Entities.ToAdd.OfType<TextMenu>().Last();
        level.Entities.toAdd.Remove(current);
        AddHintFixtureEntity(current);
        current.Focused = true;
        current.AutoScroll = false;
        return current;
    }
    modules.Add(module);
    Everest.Events.Level.OnCreatePauseMenuButtons += addHint;
    try {
        var noHint = OpenHintTestMenu();
        Check(!noHint.Items.OfType<TextMenu.Button>().Any(item => item.Label == "提示"), "A room without a HintController gained a hint");
        level.Entities.entities.Remove(noHint);
        level.Entities.current.Remove(noHint);
        var data = new EntityData { Values = new() { ["dialogId1"] = "fixture_hint_dialog", ["singleUse1"] = true } };
        var controller = (Entity)Activator.CreateInstance(controllerType, data, Microsoft.Xna.Framework.Vector2.Zero)!;
        AddHintFixtureEntity(controller);
        var menu = OpenHintTestMenu();
        var item = menu.Items.OfType<TextMenu.Button>().Single(button => button.Label == "提示");
        var policy = new ActionPolicy(new(), settingsMenus: false);
        Check(policy.CheckMenu(item) == null, "Actual Strawberry Jam hint was blocked without reset permissions");
        Check(policy.CheckMenu(new TextMenu.Button("提示") { Container = menu, OnPressed = () => { } })?.RuleId == "menu.unknown_item",
            "Localized text alone granted the hint role");
        var original = item.OnPressed;
        item.OnPressed += () => throw new Exception("Unexpected extra menu callback");
        Check(policy.CheckMenu(item)?.RuleId == "menu.unknown_item", "Extra callback retained the hint role");
        item.OnPressed = original;
        Action cancel = menu.OnCancel;
        Action otherCancel = () => throw new Exception("Unrelated cancellation ran while opening a hint");
        foreach (var altered in new[] { otherCancel, cancel + otherCancel }) {
            menu.OnCancel = altered;
            Feed("");
            menu.Selection = menu.Items.IndexOf(item);
            var blockedHint = Job();
            Feed("C");
            menu.orig_Update();
            Check(blockedHint.StopReason == "chapter_reset_blocked" && level.PauseMainMenuOpen,
                "A changed cancellation callback inherited the hint permission");
        }
        menu.OnCancel = cancel;
        Scene(Level());
        Check(policy.CheckMenu(item)?.RuleId == "menu.unknown_item", "Hint callback from a previous scene was authorized");
        Scene(level);
        using (var bytes = new MemoryStream()) {
            using (var writer = new System.Text.Json.Utf8JsonWriter(bytes)) {
                writer.WriteStartObject();
                typeof(StateExtractor).GetMethod("WritePauseMenu", flags)!.Invoke(null, new object[] { writer, menu });
                writer.WriteEndObject();
            }
            using var json = System.Text.Json.JsonDocument.Parse(bytes.ToArray());
            Check(json.RootElement.GetProperty("pauseMenu").GetProperty("items").EnumerateArray().Any(value =>
                value.TryGetProperty("id", out var id) && id.GetString() == "strawberryjam2021_menu_hint"), "Hint identity did not reach menu observation");
        }
        Feed("");
        menu.Selection = menu.Items.IndexOf(item);
        var job = Job();
        StepJob MenuWait() => new(1, new() { InputFrame.Parse("C") }, new[] { "menu_prompt" }, 1,
            false, "level", new SnapshotOptions(), false);
        var nav = MenuWait();
        Check(nav.StopReason == null, "Ordinary pause menu prevented navigation before any hint");
        Feed("C");
        menu.orig_Update();
        Check(job.StopReason == null && level.Paused && !level.PauseMainMenuOpen && level.Entities.toRemove.Contains(menu),
            "Confirming the actual hint did not close the menu and start a paused dialogue");
        Check(StoryText.PlaybackState(level) == ("playing", "pause_hint") && StoryText.InputNode(level) == null,
            "Hint opening was not recognized, or prematurely requested input");
        Check(nav.CheckChapterLoaded() && nav.StopReason == "menu_prompt", "Menu navigation did not stop at the opening hint");
        Check(MenuWait().StopReason == "menu_prompt", "An existing hint did not stop navigation before its first confirm");
        var coroutine = controller.Components.OfType<Coroutine>().Single();
        var parent = coroutine.Current;
        coroutine.Update();
        var say = (System.Collections.IEnumerator)parent.Current;
        // Substitute parsed glyphs for font/texture loading. Keep the real Mod
        // parent, native Say iterator and game session pause/unpause effects.
        var box = (Textbox)RuntimeHelpers.GetUninitializedObject(typeof(Textbox));
        box.Visible = box.Opened = box.waitingForInput = true;
        box.ease = 1;
        box.text = new FancyText.Text { Nodes = new() { new FancyText.Char {
            Character = '提', Fade = 1, Color = Microsoft.Xna.Framework.Color.White,
        } } };
        box.runRoutine = new Coroutine(box.RunRoutine());
        AddHintFixtureEntity(box);
        say.GetType().GetFields(flags).Single(field => field.FieldType == typeof(Textbox)).SetValue(say, box);
        say.GetType().GetField("<>1__state", flags)!.SetValue(say, 1);
        Check(StoryText.InputNode(level) == "dialogue" && StoryText.PlaybackState(level) == ("input", "pause_hint"),
            "Owned paused dialogue did not become an input node");
        using (var bytes = new MemoryStream()) {
            using (var writer = new System.Text.Json.Utf8JsonWriter(bytes)) {
                writer.WriteStartObject();
                StoryText.Write(writer, level);
                writer.WriteEndObject();
            }
            using var json = System.Text.Json.JsonDocument.Parse(bytes.ToArray());
            Check(json.RootElement.GetProperty("pauseHint").GetBoolean() &&
                json.RootElement.GetProperty("story")[0].GetProperty("text").GetString() == "提", "Visible hint text did not reach observation");
        }
        box.Opened = false;
        coroutine.Update();
        coroutine.Update();
        Check(!level.Paused, "The native hint did not return to gameplay once the textbox closed");
        var again = OpenHintTestMenu();
        var disabled = again.Items.OfType<TextMenu.Button>().Single(button => button.Label == "提示");
        Check(disabled.Disabled, "Single-use hint lost the native disabled state");
        Feed("");
        again.Selection = again.Items.IndexOf(disabled) - 1;
        Job();
        Feed("D");
        again.orig_Update();
        Check(again.Current != disabled && level.PauseMainMenuOpen && !CampaignMods.TryGetPauseHint(level, out _),
            "Native menu navigation selected a used single-use hint");
    } finally {
        Everest.Events.Level.OnCreatePauseMenuButtons -= addHint;
        modules.Remove(module);
    }
    Console.WriteLine("PASS: Strawberry Jam's real pause hint menu, input hook, tracked dialogue, and single-use flag");
}
SaveData.Instance = previousSaveForRetry;
AreaData.Areas = previousAreasForRetry;
// Same frame navigation must use the real TextMenu selection order, both ways.
foreach (bool intoDanger in new[] { true, false }) {
    Feed(""); var menu = intoDanger ? Menu("menu_pause_resume", "menu_pause_restartarea") : Menu("menu_pause_restartarea", "menu_pause_resume");
    var job = Job(); int before = pressed;
    Feed("D,C"); menu.orig_Update();
    Check(menu.Selection == 1, "Native navigation did not run before confirmation");
    Check(pressed == before + (intoDanger ? 0 : 1), "Combined direction+confirm used stale selection");
    Check((job.StopReason == "chapter_reset_blocked") == intoDanger, "Combined key result wrong");
}
foreach (bool allow in new[] { true, false }) {
    Scene(Level());
    Feed(""); var menu = Menu("menu_pause_return"); var job = Job(allow, exit: !allow); int before = pressed;
    Feed("C"); menu.orig_Update(); Check(pressed == before + 1, "Configured/verified departure blocked");
}
Feed(""); var restartMenu = Menu("menu_pause_restartarea"); var restartJob = Job(exit: true);
Feed("C"); restartMenu.orig_Update(); Check(restartJob.StopReason == "chapter_reset_blocked", "Handoff allowed chapter restart");

// One job may span loading frames. Its old Level grant must not reach the new
// Level, even if the game reuses Session or returns to the original instance.
foreach (bool reuseSession in new[] { false, true }) {
    var old = Level(); Scene(old); var job = Job(exit: true);
    Check(job.AllowMenuConfirmation(Menu("menu_pause_return").Items[0]), "Old Level main exit rejected");
    Check(job.AllowMenuConfirmation(Menu("menu_return_continue").Items[0]), "Second confirmation consumed grant early");
    job.NextInput();
    Bridge.AdvanceFrame(() => Scene((LevelLoader)RuntimeHelpers.GetUninitializedObject(typeof(LevelLoader))), InputFrame.Neutral);
    var next = Level(reuseSession ? old.Session : null);
    Bridge.AdvanceFrame(() => Scene(next), InputFrame.Neutral);
    job.NextInput();
    Feed(""); var menu = Menu("menu_pause_savequit"); int before = pressed;
    Feed("C"); menu.orig_Update();
    Check(job.Finished && pressed == before, "Old departure permission leaked into a new Level");
    Scene(old);
    Check(!job.AllowMenuConfirmation(Menu("menu_pause_return").Items[0]), "Revoked grant revived on old Level");
}
Scene((Scene)RuntimeHelpers.GetUninitializedObject(typeof(Scene)));
var fromMenu = Job(exit: true); Scene(Level());
Check(!fromMenu.AllowMenuConfirmation(Menu("menu_pause_return").Items[0]), "Menu job bound a future Level");
var replacedSession = Level(); Scene(replacedSession); var sessionGrant = Job(exit: true);
replacedSession.Session = (Session)RuntimeHelpers.GetUninitializedObject(typeof(Session));
Check(!sessionGrant.AllowMenuConfirmation(Menu("menu_pause_return").Items[0]), "Replacing Session preserved departure grant");
// Every permission controls only its own semantic action.
for (int mask = 0; mask < 8; mask++) {
    var permission = new ActionPermissions((mask & 1) != 0, (mask & 2) != 0, (mask & 4) != 0);
    foreach (var (label, allowed) in new[] { ("menu_pause_restartarea", permission.RestartChapter),
            ("menu_pause_return", permission.ReturnToMap), ("menu_pause_savequit", permission.SaveQuit),
            ("intro_vignette_quit", permission.ReturnToMap) }) {
        Scene(Level()); var job = Job(permissions: permission);
        Check(job.AllowMenuConfirmation(Menu(label).Items[0]) == allowed, "Permissions are coupled");
    }
}
// Display text, replacement callbacks and overridden ConfirmPressed cannot
// impersonate a trusted native action, even with a completed/departure grant.
foreach (bool completed in new[] { false, true }) {
    foreach (bool departure in new[] { false, true }) {
        var level = Level(); level.Completed = completed; Scene(level);
        var native = (TextMenu.Button)Menu("menu_pause_restartarea").Items[0];
        native.Label = "menu_pause_resume";
        Check(!Job(exit: departure).AllowMenuConfirmation(native), "Renaming restart made it safe");
        native.OnPressed += () => { };
        Check(!Job(exit: departure).AllowMenuConfirmation(native), "Multicast native action bypassed protection");
        native.OnPressed = () => { };
        Check(!Job(exit: departure).AllowMenuConfirmation(native), "Replaced native action bypassed protection");
        var forged = new TextMenu.Button(Dialog.Clean("menu_pause_resume")) { OnPressed = () => { } };
        Check(!Job(exit: departure).AllowMenuConfirmation(forged), "Safe text impersonated native callback");
        var safe = (TextMenu.Button)Menu("menu_pause_resume").Items[0];
        var derived = new ProbeButton(safe.Label, () => { }) { OnPressed = safe.OnPressed };
        Check(!Job(exit: departure).AllowMenuConfirmation(derived), "Derived ConfirmPressed bypassed native callback authentication");
        Scene(Level());
        Check(!Job(exit: departure).AllowMenuConfirmation(safe), "Old scene native callback acquired current owner grant");
    }
}
var introOwner = (IntroVignette)RuntimeHelpers.GetUninitializedObject(typeof(IntroVignette)); Scene(introOwner);
var introQuit = (TextMenu.Button)Menu("intro_vignette_quit").Items[0];
introQuit.OnPressed += () => { };
Check(!Job().AllowMenuConfirmation(introQuit), "Multicast intro quit bypassed independent return permission");
introQuit.OnPressed = () => { };
Check(!Job().AllowMenuConfirmation(introQuit), "Replaced intro quit bypassed independent return permission");
typeof(ChapterResetGuard).GetField("identitiesReady", flags)!.SetValue(null, false);
ChapterResetGuard.Available = true;
Check(!ChapterResetGuard.Available, "Dispatch availability hid failed native identity initialization");
Check(ChapterResetGuard.Initialize() && ChapterResetGuard.Available, "Identity initialization failed to restore capability");
Console.WriteLine("PASS: native owner/callback/type authentication rejects forged, modified and derived buttons across completion/departure/intro grants");
// Unfinished Level, no departure grant, not every action allowed: items that map to no known action pass only if
// they are known safe ones. A button a mod adds (or a renamed one) that restarts or leaves must not slip through.
foreach (var (label, ok) in new[] { ("menu_pause_resume", true), ("menu_pause_retry", true), ("menu_pause_skip_cutscene", true),
        ("intro_vignette_resume", true), ("intro_vignette_skip", true), ("menu_restart_cancel", true), ("menu_return_cancel", true),
        ("ordinary settings", false) }) {
    Scene(Level()); Feed(""); var menu = Menu(label); var job = Job(); int before = pressed;
    Feed("C"); menu.orig_Update();
    Check((pressed == before + 1) == ok && (job.StopReason == "chapter_reset_blocked") == !ok, "Unfinished-level whitelist: " + label);
}
{
    Scene(Level()); var partial = Job(permissions: new(false, true, false));
    Check(!partial.AllowMenuConfirmation(Menu("ordinary settings").Items[0]), "Partial permission opened unknown items");
    Check(partial.AllowMenuConfirmation(Menu("menu_pause_return").Items[0]), "Allowed return to map blocked");
    Scene(Level()); Check(Job(allow: true).AllowMenuConfirmation(Menu("ordinary settings").Items[0]), "All-allowed run checked unknown items");
    Scene(Level()); Check(!Job(exit: true).AllowMenuConfirmation(Menu("ordinary settings").Items[0]), "Verified departure allowed unknown items");
    var done = Level(); done.Completed = true; Scene(done);
    Check(!Job().AllowMenuConfirmation(Menu("ordinary settings").Items[0]), "Finished level allowed unknown items");
    Scene((Scene)RuntimeHelpers.GetUninitializedObject(typeof(Scene)));
    Check(Job().AllowMenuConfirmation(Menu("ordinary settings").Items[0]), "Menus outside a Level were whitelisted");
}
{
    // Options, Everest mod options, assist and variants: identified by their native callbacks, closed even with all
    // three permissions when the controller sends settings_menus=false; older clients keep the earlier behavior.
    Check(ChapterResetGuard.SettingsAvailable, "Settings submenu callbacks were not recognized");
    foreach (string label in new[] { "menu_pause_options", "menu_pause_modoptions", "menu_pause_assist", "menu_pause_variant" }) {
        Check(nativeCallbacks.ContainsKey(label), "Native callback missing: " + label);
        Scene(Level()); var closed = Job(allow: true, settingsMenus: false);
        Check(!closed.AllowMenuConfirmation(Menu(label).Items[0]) && closed.StopReason == "chapter_reset_blocked",
            "All-allowed run with settings closed opened " + label);
        Scene(Level()); Check(Job(allow: true).AllowMenuConfirmation(Menu(label).Items[0]), "Older all-allowed client lost " + label);
        Scene(Level()); Check(!Job(permissions: new(false, true, false)).AllowMenuConfirmation(Menu(label).Items[0]),
            "Partial permission opened " + label);
        Scene(Level()); Feed(""); var menu = Menu(label); var job = Job(allow: true, settingsMenus: false); int before = pressed;
        Feed("C"); menu.orig_Update();
        Check(pressed == before && job.StopReason == "chapter_reset_blocked", "Native confirmation opened " + label);
    }
    Scene(Level()); Check(Job(allow: true, settingsMenus: false).AllowMenuConfirmation(Menu("ordinary settings").Items[0]),
        "Closing settings submenus closed other unknown buttons");
    Scene(Level()); Check(Job(allow: true, settingsMenus: false).AllowMenuConfirmation(Menu("menu_pause_restartarea").Items[0]),
        "Closing settings submenus blocked an allowed restart");
}
Scene((Scene)RuntimeHelpers.GetUninitializedObject(typeof(Scene)));
int entries = 0;
// Replace only the scene-loading effect, then wrap it with the production hook.
using var entryEffect = new Hook(typeof(OuiChapterPanel).GetMethod("Start")!,
    (Action<OuiChapterPanel, string?>)((panel, checkpoint) => { entries++; panel.Focused = false; }));
using var entryHook = new Hook(typeof(OuiChapterPanel).GetMethod("Start")!, typeof(Hooks).GetMethod("OnChapterStart", flags)!);
AreaData.Areas = new() { new AreaData { ID = 0, SID = "test/old" }, new AreaData { ID = 1, SID = "test/target" } };
SaveData.Instance = (SaveData)RuntimeHelpers.GetUninitializedObject(typeof(SaveData));
SaveData.Instance.FileSlot = 10;
OuiChapterPanel Panel(int checkpoint = 0) {
    var panel = (OuiChapterPanel)RuntimeHelpers.GetUninitializedObject(typeof(OuiChapterPanel));
    typeof(Entity).GetField("<Components>k__BackingField", flags)!.SetValue(panel, new ComponentList(panel));
    var world = (Overworld)RuntimeHelpers.GetUninitializedObject(typeof(Overworld));
    typeof(Entity).GetProperty("Scene", flags)!.SetValue(panel, world);
    world.Current = panel;
    panel.Area = new AreaKey(0); panel.initialized = true; panel.Focused = true; panel.selectingMode = false;
    panel.wiggler = Wiggler.Create(.1f, 1);
    panel.heart = (HeartGemDisplay)RuntimeHelpers.GetUninitializedObject(typeof(HeartGemDisplay));
    panel.strawberries = (StrawberriesCounter)RuntimeHelpers.GetUninitializedObject(typeof(StrawberriesCounter));
    panel.deaths = (DeathsCounter)RuntimeHelpers.GetUninitializedObject(typeof(DeathsCounter));
    panel.checkpoints = new(); panel.checkpoint = checkpoint;
    foreach (string name in new[] { "start", "test/target|checkpoint" }) {
        var option = (OuiChapterPanel.Option)RuntimeHelpers.GetUninitializedObject(typeof(OuiChapterPanel.Option));
        option.CheckpointLevelName = name; panel.checkpoints.Add(option);
    }
    return panel;
}
{
    var panel = Panel();
    panel.modes = new();
    foreach (string id in new[] { "A", "B" }) {
        var option = (OuiChapterPanel.Option)RuntimeHelpers.GetUninitializedObject(typeof(OuiChapterPanel.Option));
        option.ID = id;
        panel.modes.Add(option);
    }
    foreach (var (focused, instantClose, ready) in new[] { (true, false, true), (false, false, false), (true, true, false) }) {
        panel.Focused = focused; panel.instantClose = instantClose;
        using var bytes = new MemoryStream();
        using (var writer = new System.Text.Json.Utf8JsonWriter(bytes)) {
            writer.WriteStartObject();
            typeof(StateExtractor).GetMethod("WriteMenu", flags)!.Invoke(null, new[] { (object)writer, panel.Scene });
            writer.WriteEndObject();
        }
        using var snapshot = System.Text.Json.JsonDocument.Parse(bytes.ToArray());
        var menu = snapshot.RootElement.GetProperty("menu");
        Check(menu.GetProperty("panelReady").GetBoolean() == ready
            && menu.GetProperty("panelModes").EnumerateArray().Select(x => x.GetString()).SequenceEqual(new[] { "A", "B" }),
            "Chapter panel navigation readiness or native option IDs were reported incorrectly");
    }
}
foreach (bool tas in new[] { false, true }) {
    Feed("", tas); var panel = Panel(); var job = Job(entry: new("test/target", 10)); int before = entries;
    Feed(tas ? "R,J" : "R,C", tas); panel.orig_Update();
    Check(panel.checkpoint == 1 && entries == before && !job.Finished && panel.Focused, "Direction+confirm was misidentified as entry");
    // Still holding confirm creates no new native edge: nothing should start.
    Feed(tas ? "J" : "C", tas); panel.orig_Update();
    Check(entries == before && !job.Finished, "Held confirmation became a new entry");
    Feed("", tas); Feed(tas ? "J" : "C", tas); panel.orig_Update();
    Check(entries == before + 1 && !job.Finished, "Checkpoint destination prefix was not resolved");
    Feed("", tas); panel = Panel(1); job = Job(entry: new("test/old", 10)); before = entries;
    Feed(tas ? "R,J" : "R,C", tas); panel.orig_Update();
    Check(job.StopReason == "entry_blocked" && entries == before && panel.Focused, "Direction at edge bypassed actual wrong-map entry guard");
}
Feed(""); var wrongSlot = Panel(1); var slotJob = Job(entry: new("test/target", 11)); int prior = entries;
Feed("C"); wrongSlot.orig_Update(); Check(slotJob.Finished && entries == prior && wrongSlot.Focused, "Wrong-slot entry executed side effects");
// The same SID has distinct A/B/C destinations. Retain native Panel.Update's
// direction priority, checkpoint SID resolution and confirmation dispatch.
foreach (bool tas in new[] { false, true }) {
    foreach (AreaMode mode in new[] { AreaMode.Normal, AreaMode.BSide, AreaMode.CSide }) {
        Feed("", tas); var panel = Panel(1); panel.Area = new AreaKey(0, mode);
        var job = Job(entry: new(null, 10, new[] { new MapIdentity("test/target", "A") }));
        int before = entries;
        Feed(tas ? "J" : "C", tas); panel.orig_Update();
        Check((entries == before + 1) == (mode == AreaMode.Normal), "Visited-map set failed to distinguish native map sides");
        Check((job.StopReason == "entry_blocked") == (mode != AreaMode.Normal), "Wrong-side entry was not intercepted");
        if (mode != AreaMode.Normal) Check(panel.Focused, "Blocked entry changed panel focus");
        if (!tas && mode == AreaMode.BSide) {
            using var bytes = new MemoryStream();
            using (var writer = new System.Text.Json.Utf8JsonWriter(bytes)) {
                writer.WriteStartObject(); job.WriteResult(writer); writer.WriteEndObject();
            }
            Console.WriteLine("VISITED_MAP_BLOCK_JSON:" + System.Text.Encoding.UTF8.GetString(bytes.ToArray()));
        }
    }
    Feed("", tas); var compoundPanel = Panel();
    var compoundJob = Job(entry: new(null, 10, new[] { new MapIdentity("test/target", "A") }));
    int initial = entries;
    Feed(tas ? "R,J" : "R,C", tas); compoundPanel.orig_Update();
    Check(compoundPanel.checkpoint == 1 && entries == initial && !compoundJob.Finished,
        "Visited-map policy rejected native direction priority in compound input");
    Feed("", tas); Feed(tas ? "J" : "C", tas); compoundPanel.orig_Update();
    Check(entries == initial + 1 && !compoundJob.Finished, "Visited checkpoint entry blocked after movement");
}
Check(new MapEntryGuard(null, 10, Array.Empty<MapIdentity>()).Check("test/target", 10)?.RuleId == "target.maps",
    "Empty visited-map set opened entry");
Check(new MapEntryGuard(null, 11, new[] { new MapIdentity("test/target", "A") }).Check("test/target", 10)?.RuleId == "target.save_slot",
    "Visited-map set bypassed save-slot identity");
foreach (string entry in new[] {
    "{\"sid\":\"test/target\",\"maps\":[]}", "{\"maps\":null}", "{\"maps\":[{}]}",
    "{\"maps\":[{\"sid\":\"test/target\",\"side\":\"D\"}]}",
    "{\"maps\":[{\"sid\":\"\",\"side\":\"A\"}]}",
    "{\"maps\":[{\"sid\":\"test/target\",\"side\":\"A\",\"extra\":1}]}",
    "{\"maps\":[{\"sid\":\"test/target\",\"side\":\"A\"},{\"sid\":\"test/target\",\"side\":\"A\"}]}"
}) {
    using var data = System.Text.Json.JsonDocument.Parse("{\"entry_guard\":" + entry + "}");
    try { ActionPolicy.Read(data.RootElement); throw new Exception("Malformed map set accepted: " + entry); }
    catch (FormatException) { }
}
{
    using var data = System.Text.Json.JsonDocument.Parse("""
        {"action_policy":{"version":1,"permissions":{"restart_chapter":false,"return_to_map":false,"save_quit":false},
         "departure":"none","entry_target":{"slot":10,"maps":[{"sid":"test/target","side":"B"}]}}}
        """);
    var policy = ActionPolicy.Read(data.RootElement);
    Check(policy.Entry?.Check("test/target", 10, "B") == null && policy.Entry?.Check("test/target", 10, "A") != null,
        "Canonical map set was not applied");
}
// Read production SaveData statistics, not a precomputed list of allowed maps.
// New/unlocked/cheat saves have no positive entry evidence. CurrentSession is
// the native committed identity even before its first counted gameplay tick.
{
    var save = new SaveData { Areas = new() { new AreaStats(0), new AreaStats(1) }, LevelSets = new(),
        UnlockedAreas = 99, CheatMode = true };
    Check(VisitedMaps.Read(save).Count == 0, "Unlocks or default LastArea were mistaken for map entry");
    save.Areas[0].Modes[0].TimePlayed = 1;
    save.Areas[1].Modes[1].Deaths = 1;
    var visited = VisitedMaps.Read(save);
    Check(visited.SequenceEqual(new[] { new MapIdentity("test/old", "A"), new MapIdentity("test/target", "B") }),
        "Entered-map evidence lost SID/side identity");
    var session = (Session)RuntimeHelpers.GetUninitializedObject(typeof(Session));
    session.Area = new AreaKey(1, AreaMode.CSide); save.CurrentSession_Safe = session;
    Check(VisitedMaps.Read(save).Contains(new("test/target", "C")), "Zero-time committed session was omitted");
    save.CurrentSession_Safe = null;
    save.CurrentSession = session;
    Check(VisitedMaps.Read(save).Contains(new("test/target", "C")), "Deserialized raw saved Session was omitted before initialization");
    save.CurrentSession = null;
    save.LevelSets.Add(new LevelSetStats { Areas = new() { new AreaStats(1) } });
    save.LevelSets[0].Areas[0].Modes[2].Checkpoints.Add("checkpoint");
    Check(VisitedMaps.Read(save).Contains(new("test/target", "C")), "Active level-set statistics were omitted");
    using var bytes = new MemoryStream();
    using (var writer = new System.Text.Json.Utf8JsonWriter(bytes)) System.Text.Json.JsonSerializer.Serialize(writer, VisitedMaps.Read(save));
    Check(System.Text.Encoding.UTF8.GetString(bytes.ToArray()).Contains("\"sid\":\"test/target\",\"side\":\"C\""),
        "Visited map wire identity does not use lowercase sid/side");
    var candidate = (OuiFileSelectSlot)RuntimeHelpers.GetUninitializedObject(typeof(OuiFileSelectSlot));
    candidate.Exists = true; candidate.FileSlot = 10; candidate.SaveData = save;
    var missing = (OuiFileSelectSlot)RuntimeHelpers.GetUninitializedObject(typeof(OuiFileSelectSlot));
    missing.FileSlot = 11;
    var corrupt = (OuiFileSelectSlot)RuntimeHelpers.GetUninitializedObject(typeof(OuiFileSelectSlot));
    corrupt.Exists = true; corrupt.FileSlot = 12; corrupt.SaveData = save; corrupt.Corrupted = true;
    var fileSelect = (OuiFileSelect)RuntimeHelpers.GetUninitializedObject(typeof(OuiFileSelect));
    fileSelect.SlotIndex = -1; // No selected slot/button submenu is part of this snapshot.
    fileSelect.Slots = new[] { candidate, missing, corrupt };
    var overworld = (Overworld)RuntimeHelpers.GetUninitializedObject(typeof(Overworld)); overworld.Current = fileSelect;
    using var menuBytes = new MemoryStream();
    using (var writer = new System.Text.Json.Utf8JsonWriter(menuBytes)) {
        writer.WriteStartObject();
        typeof(StateExtractor).GetMethod("WriteMenu", flags)!.Invoke(null, new object[] { writer, overworld });
        writer.WriteEndObject();
    }
    using var menu = System.Text.Json.JsonDocument.Parse(menuBytes.ToArray());
    var slots = menu.RootElement.GetProperty("menu").GetProperty("slots");
    Check(slots[0].GetProperty("visited_maps").GetArrayLength() == 3 &&
        slots[1].GetProperty("visited_maps").ValueKind == System.Text.Json.JsonValueKind.Null &&
        slots[2].GetProperty("visited_maps").ValueKind == System.Text.Json.JsonValueKind.Null,
        "Candidate file-slot snapshot lost historical maps or granted missing/corrupt data");
}
Console.WriteLine("PASS: visited-map sets enforce native SID/side/slot before entry; compound inputs retain native dispatch; positive save evidence excludes unlocks");
// A saved Session resumes from file selection without passing Panel.Start.
// Reject before the real native handler changes SaveData.Instance or starts a
// wipe; retain the actual candidate data, slot and Session identity.
var fileContinue = typeof(OuiFileSelectSlot).GetMethod("OnContinueSelected", flags)!;
using (var fileHook = new Hook(fileContinue, typeof(Hooks).GetMethod("OnFileContinue", flags)!)) {
    foreach (var (slot, mode) in new[] { (11, AreaMode.Normal), (10, AreaMode.BSide) }) {
        var candidate = new SaveData();
        var savedSession = (Session)RuntimeHelpers.GetUninitializedObject(typeof(Session));
        savedSession.Area = new AreaKey(1, mode); savedSession.InArea = true;
        // Deserialized file data can still have only the vanilla CurrentSession.
        candidate.CurrentSession = savedSession;
        var file = (OuiFileSelectSlot)RuntimeHelpers.GetUninitializedObject(typeof(OuiFileSelectSlot));
        file.SaveData = candidate; file.FileSlot = slot;
        var currentSave = SaveData.Instance;
        var job = Job(entry: new(null, 10, new[] { new MapIdentity("test/target", "A") }));
        fileContinue.Invoke(file, null);
        Check(job.StopReason == "entry_blocked" && ReferenceEquals(SaveData.Instance, currentSave) && !file.StartingGame,
            "Saved-session file resume bypassed entry policy or changed native state before denial");
    }
    // No Session and an unfinished intro makes Continue enter the first area.
    // The denial must happen at Continue, before StartingGame and SaveData.Start.
    var emptyCandidate = new SaveData { Areas = new() { new AreaStats(0), new AreaStats(1) }, LevelSets = new() };
    var emptyFile = (OuiFileSelectSlot)RuntimeHelpers.GetUninitializedObject(typeof(OuiFileSelectSlot));
    emptyFile.SaveData = emptyCandidate; emptyFile.FileSlot = 10;
    var instanceBefore = SaveData.Instance;
    var emptyJob = Job(entry: new(null, 10, Array.Empty<MapIdentity>()));
    fileContinue.Invoke(emptyFile, null);
    Check(emptyJob.StopReason == "entry_blocked" && !emptyFile.StartingGame && ReferenceEquals(SaveData.Instance, instanceBefore),
        "Empty-session first-area denial occurred after native Continue side effects");
    // Match AfterInitialize's raw LastArea migration without writing safe fields.
    emptyCandidate.LastArea = new AreaKey(1);
    var rawAreaJob = Job(entry: new(null, 10, new[] { new MapIdentity("test/target", "A") }));
    Check(rawAreaJob.AllowSaveEntry(emptyCandidate, 10) && emptyCandidate.LastArea_Safe.ID == 0,
        "Pre-initialization destination did not use native raw-to-safe LastArea migration");
}
var fileNewGame = typeof(OuiFileSelectSlot).GetMethod("OnNewGameSelected", flags)!;
using (var newFileHook = new Hook(fileNewGame, typeof(Hooks).GetMethod("OnFileNewGame", flags)!)) {
    var file = (OuiFileSelectSlot)RuntimeHelpers.GetUninitializedObject(typeof(OuiFileSelectSlot)); file.FileSlot = 10;
    var instanceBefore = SaveData.Instance;
    var newJob = Job(entry: new(null, 10, Array.Empty<MapIdentity>()));
    fileNewGame.Invoke(file, null);
    Check(newJob.StopReason == "entry_blocked" && !file.StartingGame && ReferenceEquals(SaveData.Instance, instanceBefore),
        "Visited-map mode created or switched a new save before refusing it");
    using var bytes = new MemoryStream();
    using (var writer = new System.Text.Json.Utf8JsonWriter(bytes)) {
        writer.WriteStartObject(); newJob.WriteResult(writer); writer.WriteEndObject();
    }
    Console.WriteLine("NEW_SAVE_BLOCK_JSON:" + System.Text.Encoding.UTF8.GetString(bytes.ToArray()));
}
Check(Job(entry: new(null, null)).AllowNewSave(10), "Owner startup without visited-map restriction lost native new-save capability");
foreach (string method in new[] { "EnterFirstArea", nameof(LevelEnter.Go) }) {
    MethodInfo native = method == "EnterFirstArea" ? typeof(OuiFileSelectSlot).GetMethod(method, flags)! : typeof(LevelEnter).GetMethod(method, flags)!;
    MethodInfo wrapper = typeof(Hooks).GetMethod(method == "EnterFirstArea" ? "OnFirstArea" : "OnLevelEnter", flags)!;
    foreach (AreaMode mode in new[] { AreaMode.Normal, AreaMode.BSide }) {
        SaveData.Instance.LastArea_Safe = new AreaKey(1, mode);
        var session = (Session)RuntimeHelpers.GetUninitializedObject(typeof(Session)); session.Area = new AreaKey(1, mode);
        int entered = 0;
        using var effect = method == "EnterFirstArea"
            ? new Hook(native, (Action<OuiFileSelectSlot>)(_ => entered++))
            : new Hook(native, (Action<Session, bool>)((_, _) => entered++));
        using var guarded = new Hook(native, wrapper);
        var job = Job(entry: new(null, 10, new[] { new MapIdentity("test/target", "A") }));
        if (method == "EnterFirstArea") native.Invoke(RuntimeHelpers.GetUninitializedObject(typeof(OuiFileSelectSlot)), null);
        else LevelEnter.Go(session, true);
        Check((entered == 1) == (mode == AreaMode.Normal) && (job.StopReason == "entry_blocked") == (mode != AreaMode.Normal),
            "First-area/shared-entry path ignored map-side permission: " + method);
    }
}
Console.WriteLine("PASS: file-selection saved/empty-session resume and new-save entry reject before StartingGame/SaveData.Start/wipe; first-area and LevelEnter.Go share SID/side/slot policy");
{
    var previousAreas = AreaData.Areas;
    var previousSave = SaveData.Instance;
    var previousScene = Engine.Scene;
    var nextScene = typeof(Engine).GetField("nextScene", flags)!;
    var previousNext = nextScene.GetValue(engine);
    try {
        AreaData.Areas = Enumerable.Range(0, 9).Select(id => new AreaData { ID = id, SID = $"test/{id}" }).ToList();
        AreaData.Areas[7].SID = SummitEpilogue.Summit;
        AreaData.Areas[8].SID = SummitEpilogue.Epilogue;
        Tracker.Initialize();
        var map = AreaData.Areas[8];
        var room = (LevelData)RuntimeHelpers.GetUninitializedObject(typeof(LevelData));
        room.Name = "start";
        room.Bounds = new Microsoft.Xna.Framework.Rectangle(-10, -10, 100, 100);
        var mode = new ModeProperties { AudioState = new AudioState("", "") };
        mode.MapData = (MapData)RuntimeHelpers.GetUninitializedObject(typeof(MapData));
        mode.MapData.Data = map;
        mode.MapData.ModeData = mode;
        mode.MapData.Levels = new() { room };
        map.Mode = new[] { mode };
        SaveData.Instance = new SaveData { FileSlot = 10, LevelSets = new(),
            Areas = Enumerable.Range(0, 9).Select(id => new AreaStats(id)).ToList() };

        var session = new Session { Area = new AreaKey(7), Level = "credits-summit", Time = 123456, StartedFromBeginning = true };
        var level = Level(session);
        level.Completed = true;
        Scene(level);
        var credits = (CS07_Credits)RuntimeHelpers.GetUninitializedObject(typeof(CS07_Credits));
        typeof(CS07_Credits).GetField("gotoEpilogue", flags)!.SetValue(credits, true);
        var end = typeof(CS07_Credits).GetMethod(nameof(CS07_Credits.OnEnd))!;
        using var bus = new Hook(typeof(Audio).GetMethod(nameof(Audio.BusMuted), flags)!,
            (Func<string, bool?, bool>)((_, _) => false));
        using var creditsGuard = new Hook(end, typeof(Hooks).GetMethod("OnSummitCreditsEnd", flags)!);
        using var levelGuard = new Hook(typeof(LevelEnter).GetMethod(nameof(LevelEnter.Go), flags)!,
            typeof(Hooks).GetMethod("OnLevelEnter", flags)!);

        foreach (var (slot, complete, optedIn, creditsRoom, allowed) in new[] {
                (11, true, true, "credits-summit", false), (10, false, true, "credits-summit", false),
                (10, true, false, "credits-summit", false), (10, true, true, "credits-summit", true),
                (10, true, true, "credits-prologue", true) }) {
            nextScene.SetValue(engine, null);
            level.Completed = complete;
            session.Level = creditsRoom;
            var job = Job(entry: new(SummitEpilogue.Summit, slot), nativeAreaEntry: optedIn);
            end.Invoke(credits, new object[] { level });
            Check(job.StopReason == (allowed ? "native_transition" : "entry_blocked"), "Credits entry did not protect the correct step boundary");
            Check((nextScene.GetValue(engine) is LevelEnter) == allowed, "Unexpected native tail scene");
            if (nextScene.GetValue(engine) is LevelEnter destination) {
                using var stream = new MemoryStream();
                using (var writer = new System.Text.Json.Utf8JsonWriter(stream)) {
                    writer.WriteStartObject(); SummitEpilogue.Write(writer, destination); writer.WriteEndObject();
                }
                using var json = System.Text.Json.JsonDocument.Parse(stream.ToArray());
                var proof = json.RootElement.GetProperty("summitEpilogue");
                Check(proof.GetProperty("chapterTimeTicks").GetInt64() == session.Time, "Footer used the destination timer");
            }
        }
        nextScene.SetValue(engine, null);
        var directJob = Job(entry: new(SummitEpilogue.Summit, 10), nativeAreaEntry: true);
        LevelEnter.Go(new Session { Area = new AreaKey(8) }, false);
        Check(directJob.StopReason == "entry_blocked" && nextScene.GetValue(engine) == null, "Direct epilogue entry bypassed the guard");
        Console.WriteLine("PASS: real Summit credits OnEnd enters Epilogue under the Summit guard, records source ticks and stops input; wrong slot, unfinished Summit and direct entry rejected");
    } finally {
        AreaData.Areas = previousAreas;
        SaveData.Instance = previousSave;
        Scene(previousScene);
        nextScene.SetValue(engine, previousNext);
    }
}
foreach (string invalid in new[] {
    "{\"version\":2}", "{\"version\":true}", "{\"version\":\"1\"}",
    "{\"version\":1,\"permissions\":{\"restart_chapter\":false,\"return_to_map\":false,\"save_quit\":false,\"unknown\":true},\"departure\":\"none\"}",
    "{\"version\":1,\"permissions\":{\"restart_chapter\":1,\"return_to_map\":false,\"save_quit\":false},\"departure\":\"none\"}",
    "{\"version\":1,\"permissions\":{\"restart_chapter\":false,\"return_to_map\":false,\"save_quit\":false},\"departure\":\"always\"}",
    "{\"version\":1,\"permissions\":{\"restart_chapter\":true,\"return_to_map\":true,\"save_quit\":true},\"departure\":\"none\",\"settings_menus\":\"no\"}",
}) {
    using var data = System.Text.Json.JsonDocument.Parse("{\"action_policy\":" + invalid + "}");
    try { ActionPolicy.Read(data.RootElement); throw new Exception("Malformed policy accepted"); }
    catch (FormatException) { }
}
using (var data = System.Text.Json.JsonDocument.Parse("""
    {"allow_chapter_reset":true,"allow_map_exit":true,"action_policy":{"version":1,
     "permissions":{"restart_chapter":false,"return_to_map":false,"save_quit":false},"departure":"none",
     "entry_target":{"sid":"test/target","slot":10}}}
    """)) {
    var policy = ActionPolicy.Read(data.RootElement);
    Check(!policy.Permissions.RestartChapter && policy.CheckMenu(Menu("menu_pause_savequit").Items[0]) != null,
        "Legacy arguments overrode canonical permissions");
    Check(policy.Entry?.Check("wrong", 10)?.RuleId == "target.map", "Canonical mandatory target missing");
    Check(policy.SettingsMenus, "A client without settings_menus lost the earlier behavior");
}
using (var data = System.Text.Json.JsonDocument.Parse("""
    {"action_policy":{"version":1,"permissions":{"restart_chapter":true,"return_to_map":true,"save_quit":true},
     "departure":"none","settings_menus":false}}
    """)) {
    var policy = ActionPolicy.Read(data.RootElement);
    Scene(Level());
    Check(!policy.SettingsMenus && policy.CheckMenu(Menu("menu_pause_options").Items[0])?.RuleId == "menu.settings",
        "settings_menus=false did not close the options submenu");
}
Console.WriteLine("PASS: production IL hook + real TextMenu + virtual buttons + StepJob: native/TAS resets, secondary confirmations, safe callbacks, simultaneous direction+confirm, configured allow and verified departure");
Console.WriteLine("PASS: cross-Level/loading grants revoked, split permissions, actual Panel direction priority/held input/checkpoint destination/save-slot entry hooks");
Console.WriteLine("PASS: missing menu injection point only disables the guard; unfinished-level whitelist (partial/all/departure/finished/outside Level)");

// Exercise both production tick paths. Only external input-binding, audio and
// snapshot/IPC boundaries are replaced; loading, jobs, accounting and freezing
// keep their production implementations.
using (var noInstall = new Hook(typeof(InputInjector).GetMethod("Install", flags)!, (Action)(() => { })))
using (var noUninstall = new Hook(typeof(InputInjector).GetMethod("Uninstall", flags)!, (Action)(() => { })))
using (var noAudio = new Hook(typeof(Bridge).GetMethod("SetAudio", flags)!, (Action<Bridge.AudioMode>)(_ => { })))
using (var snapshot = new Hook(typeof(StateExtractor).GetMethod("WriteSnapshot", flags)!,
        (Action<System.Text.Json.Utf8JsonWriter, SnapshotOptions>)((w, _) => w.WriteString("scene", Engine.Scene.GetType().Name)))) {
    string? received = null;
    using var send = new Hook(typeof(IpcServer).GetMethod("Send", flags)!, (Action<string>)(s => received = s));
    using var tokens = new Hook(typeof(ClockServer).GetMethod("TryTakeToken", flags)!,
        (TestToken)((int _, out long token) => { token = 1; return true; }));
    typeof(Bridge).GetProperty("Active", flags)!.SetValue(null, true);
    foreach (bool locked in new[] { false, true }) {
        Scene((LevelLoader)RuntimeHelpers.GetUninitializedObject(typeof(LevelLoader)));
        var job = new StepJob(99, new() { InputFrame.Neutral, InputFrame.Parse("C"), InputFrame.Neutral },
            new[] { "chapter_loaded" }, 4, false, "level", new SnapshotOptions(), false);
        typeof(Bridge).GetField("job", flags)!.SetValue(null, job);
        var loaded = Level(); int updates = 0; received = null;
        typeof(Bridge).GetMethod(locked ? "LockstepTick" : "NormalTick", flags)!.Invoke(null,
            new object[] { (Action)(() => { updates++; Scene(loaded); }) });
        Check(updates == 1 && job.Finished && job.StopReason == "chapter_loaded" && Bridge.Frozen,
            "Loading failed to freeze before leftover menu confirmation: " + locked);
        using var response = System.Text.Json.JsonDocument.Parse(received!);
        var result = response.RootElement.GetProperty("result");
        Check(result.GetProperty("consumed").GetInt32() == 0 && job.LoadingFrames == 1,
            "Loading consumed leftover menu input: " + locked);
        Check(!job.AllowNextInput(), "Frozen job still accepts menu input");
        typeof(Bridge).GetField("pendingAck", flags)!.SetValue(null, null);
    }
    foreach (Scene loaded in new Scene[] { Level(),
            (IntroVignette)RuntimeHelpers.GetUninitializedObject(typeof(IntroVignette)),
            (LevelEnter)RuntimeHelpers.GetUninitializedObject(typeof(LevelEnter)) }) {
        Scene(loaded);
        var job = new StepJob(100, new() { InputFrame.Parse("C") }, new[] { "chapter_loaded" }, 1,
            false, "level", new SnapshotOptions(), false);
        Check(job.Finished && job.StopReason == "chapter_loaded", "Existing chapter did not stop before input");
    }
    foreach (bool locked in new[] { false, true }) {
        foreach (Scene loading in new Scene[] {
                (LevelExit)RuntimeHelpers.GetUninitializedObject(typeof(LevelExit)),
                (LevelLoader)RuntimeHelpers.GetUninitializedObject(typeof(LevelLoader)),
                (OverworldLoader)RuntimeHelpers.GetUninitializedObject(typeof(OverworldLoader)) })
        foreach (Scene loaded in new Scene[] { Level(),
                (AreaComplete)RuntimeHelpers.GetUninitializedObject(typeof(AreaComplete)),
                (Overworld)RuntimeHelpers.GetUninitializedObject(typeof(Overworld)) }) {
            Scene(loading);
            var job = new StepJob(101, new() { InputFrame.Parse("C") }, new[] { "reload_ready" }, 4,
                false, "level", new SnapshotOptions(), false);
            typeof(Bridge).GetField("job", flags)!.SetValue(null, job);
            int updates = 0; received = null;
            typeof(Bridge).GetMethod(locked ? "LockstepTick" : "NormalTick", flags)!.Invoke(null,
                new object[] { (Action)(() => { updates++; Scene(loaded); }) });
            using var response = System.Text.Json.JsonDocument.Parse(received!);
            Check(updates == 1 && job.Finished && job.StopReason == "reload_ready" && job.LoadingFrames == 1 &&
                response.RootElement.GetProperty("result").GetProperty("consumed").GetInt32() == 0,
                "Reload boundary consumed input or advanced the loaded scene: " + loaded.GetType().Name);
            typeof(Bridge).GetField("pendingAck", flags)!.SetValue(null, null);
            var alreadyLoaded = new StepJob(102, new() { InputFrame.Parse("C") }, new[] { "reload_ready" }, 1,
                false, "level", new SnapshotOptions(), false);
            Check(alreadyLoaded.StopReason == "reload_ready", "Already loaded scene failed to stop before input");
        }
    }
    // Native save completion belongs to Celeste.Update, before Engine.Update.
    // Maintenance must let that outer update finish without consuming a menu
    // placeholder or advancing gameplay/recording while disk I/O is pending.
    foreach (bool locked in new[] { false, true })
    foreach (Scene savingScene in new Scene[] { Level(), (Overworld)RuntimeHelpers.GetUninitializedObject(typeof(Overworld)) }) {
        Scene(savingScene);
        typeof(UserIO).GetProperty("Saving", flags)!.SetValue(null, true);
        var waiting = new StepJob(103, new() { InputFrame.Parse("C") }, new[] { "reload_ready" }, 4,
            false, "level", new SnapshotOptions(), false);
        typeof(Bridge).GetField("job", flags)!.SetValue(null, waiting);
        Check(waiting.WaitingForReloadSave && !waiting.Finished, "Pending save did not enter maintenance wait");
        long frame = Bridge.Frame; received = null;
        typeof(Bridge).GetMethod(locked ? "LockstepTick" : "NormalTick", flags)!.Invoke(null,
            new object[] { (Action)(() => {
                Check(BridgeRuntime.ShouldHaltEngineUpdate(), "Saving wait advanced the scene");
                typeof(UserIO).GetProperty("Saving", flags)!.SetValue(null, false);
            }) });
        using var response = System.Text.Json.JsonDocument.Parse(received!);
        Check(waiting.StopReason == "reload_ready" && waiting.LoadingFrames == 0 && Bridge.Frame == frame &&
            response.RootElement.GetProperty("result").GetProperty("consumed").GetInt32() == 0,
            "Save completion consumed placeholder input or recorded a frame");
    }
    typeof(Bridge).GetField("job", flags)!.SetValue(null, null);
    foreach (bool locked in new[] { false, true }) {
        var loader = (OverworldLoader)RuntimeHelpers.GetUninitializedObject(typeof(OverworldLoader));
        typeof(Scene).GetField("<Entities>k__BackingField", flags)!.SetValue(loader, new EntityList(loader));
        var card = (Postcard)RuntimeHelpers.GetUninitializedObject(typeof(Postcard));
        card.Visible = true;
        loader.postcard = card;
        Scene(loader);
        var wait = new StepJob(108, new() { InputFrame.Parse("C") }, new[] { "reload_ready" }, 4,
            false, "level", new SnapshotOptions(), false);
        typeof(Bridge).GetField("job", flags)!.SetValue(null, wait);
        long frame = Bridge.Frame; int updates = 0; received = null;
        typeof(Bridge).GetMethod(locked ? "LockstepTick" : "NormalTick", flags)!.Invoke(null,
            new object[] { (Action)(() => {
                updates++; loader.loaded = true;
                typeof(Entity).GetProperty("Scene", flags)!.SetValue(card, loader);
            }) });
        using var response = System.Text.Json.JsonDocument.Parse(received!);
        Check(updates == 1 && wait.StopReason == "reload_ready" && wait.LoadingFrames == 1 &&
            response.RootElement.GetProperty("result").GetProperty("consumed").GetInt32() == 0,
            "Loader postcard consumed its placeholder confirmation");
        typeof(Bridge).GetField("pendingAck", flags)!.SetValue(null, null);
        Check(Bridge.Frozen && Bridge.OwnsInput && !Bridge.IsLoading() && ReloadBoundary.Capture().requires_origin_hold,
            "Stable loader presentation did not become a controlled preserve boundary");
        typeof(Bridge).GetMethod(locked ? "LockstepTick" : "NormalTick", flags)!.Invoke(null,
            new object[] { (Action)(() => Check(BridgeRuntime.ShouldHaltEngineUpdate(), "Idle loader presentation advanced")) });
        Check(Bridge.Frame == frame + 1, "Idle loader presentation advanced a recording frame");
        loader.Entities.current.Add(card);
        card.alpha = 0;
        Check(ReloadBoundary.LoaderPresentation(loader), "Zero-alpha attached animation lost its preserve boundary");
        card.RemoveSelf();
        Check(ReferenceEquals(card.Scene, loader) && loader.Entities.toRemove.Contains(card) && !ReloadBoundary.LoaderPrompt(loader) &&
            Bridge.IsLoading(), "Queued postcard removal froze the update needed to detach it");
        typeof(Entity).GetProperty("Scene", flags)!.SetValue(card, null);
        Check(!ReloadBoundary.LoaderPresentation(loader) && Bridge.IsLoading(), "Removed postcard retained a stale preserve boundary");
    }
    Console.WriteLine("PASS: background loader becomes a controlled postcard boundary at zero consumed input, then remains frozen until explicit action");
    foreach (bool locked in new[] { false, true }) {
        var loader = (OverworldLoader)RuntimeHelpers.GetUninitializedObject(typeof(OverworldLoader));
        typeof(Scene).GetField("<Entities>k__BackingField", flags)!.SetValue(loader, new EntityList(loader));
        var card = (Postcard)RuntimeHelpers.GetUninitializedObject(typeof(Postcard));
        card.Visible = true; loader.postcard = card;
        Scene(loader);
        var menuWait = new StepJob(109, new() { InputFrame.Parse("C") }, new[] { "menu_prompt", "chapter_loaded" }, 4,
            false, "level", new SnapshotOptions(), false);
        typeof(Bridge).GetField("job", flags)!.SetValue(null, menuWait);
        int updates = 0; received = null;
        typeof(Bridge).GetMethod(locked ? "LockstepTick" : "NormalTick", flags)!.Invoke(null,
            new object[] { (Action)(() => {
                updates++; typeof(Entity).GetProperty("Scene", flags)!.SetValue(card, loader);
            }) });
        using var response = System.Text.Json.JsonDocument.Parse(received!);
        Check(updates == 1 && menuWait.StopReason == "menu_prompt" && menuWait.LoadingFrames == 1 &&
            response.RootElement.GetProperty("result").GetProperty("consumed").GetInt32() == 0 && !loader.loaded,
            "Menu macro consumed a retained confirm at the first attached loader prompt");
        typeof(Bridge).GetField("pendingAck", flags)!.SetValue(null, null);
        var alreadyPrompt = new StepJob(110, new() { InputFrame.Parse("C") }, new[] { "menu_prompt" }, 4,
            false, "level", new SnapshotOptions(), false);
        Check(alreadyPrompt.StopReason == "menu_prompt", "Existing loader prompt did not stop menu macro at zero input");
        var legacyLoad = new StepJob(111, new() { InputFrame.Parse("C") }, new[] { "chapter_loaded" }, 4,
            false, "level", new SnapshotOptions(), false);
        Check(legacyLoad.StopReason == "chapter_loaded", "Legacy chapter boundary missed an attached loader prompt");
    }
    typeof(Bridge).GetField("job", flags)!.SetValue(null, null);
    Console.WriteLine("PASS: menu-specific prompt stops discard no input and never confirm an attached loader card, even before background loading finishes");
    foreach (Scene preserved in new Scene[] {
            (Overworld)RuntimeHelpers.GetUninitializedObject(typeof(Overworld)),
            (LevelEnter)RuntimeHelpers.GetUninitializedObject(typeof(LevelEnter)),
            (IntroVignette)RuntimeHelpers.GetUninitializedObject(typeof(IntroVignette)),
            (Scene)RuntimeHelpers.GetUninitializedObject(typeof(Scene)) }) {
        Scene(preserved); SaveData.Instance = null;
        var boundary = ReloadBoundary.Capture();
        Check(boundary.mode == "preserve" && boundary.save == null && boundary.session == null,
            "Non-Level scene requires a save/session or gets room replacement");
        using var acquireArgs = System.Text.Json.JsonDocument.Parse("{\"enabled\":true}");
        typeof(Bridge).GetMethod("Handle", flags)!.Invoke(null, new object[] { new Request(104, "reload_boundary", acquireArgs.RootElement) });
        using var acquireReply = System.Text.Json.JsonDocument.Parse(received!);
        Check(acquireReply.RootElement.GetProperty("acquired").GetBoolean() && Bridge.Frozen && Bridge.OwnsInput,
            "Menu maintenance boundary failed to freeze/own input");
        long frame = Bridge.Frame;
        // The resident FreezeGate calls BridgeRuntime.ShouldHaltEngineUpdate after
        // MInput.Update; start from a released gate so the boundary must close it.
        BridgeRuntime.EngineHalted = false;
        typeof(Bridge).GetMethod("NormalTick", flags)!.Invoke(null, new object[] { (Action)(() => Check(BridgeRuntime.ShouldHaltEngineUpdate() &&
            !BridgeRuntime.FeedInputThisFrame, "Boundary advanced menu")) });
        Check(Bridge.Frame == frame, "Boundary incremented menu clock");
        string exported = Bridge.ExportReloadState();
        Check(!(bool)typeof(Bridge).GetField("reloadBoundaryHeld", flags)!.GetValue(null)!, "Export retained the payload boundary after transfer");
        Bridge.ImportReloadState(exported);
        using var identity = System.Text.Json.JsonDocument.Parse(exported);
        Check(identity.RootElement.GetProperty("identity").GetProperty("scene").GetString() == preserved.GetType().FullName,
            "Scene identity lost its full type");
        Scene((OverworldLoader)RuntimeHelpers.GetUninitializedObject(typeof(OverworldLoader)));
        try { Bridge.ImportReloadState(exported); throw new Exception("Changed reload identity was accepted"); }
        catch (InvalidOperationException) { }
    }
    Scene((Overworld)RuntimeHelpers.GetUninitializedObject(typeof(Overworld)));
    using (var acquireArgs = System.Text.Json.JsonDocument.Parse("{\"enabled\":true}"))
    using (var releaseArgs = System.Text.Json.JsonDocument.Parse("{\"enabled\":false}")) {
        typeof(Bridge).GetMethod("Handle", flags)!.Invoke(null, new object[] { new Request(105, "reload_boundary", acquireArgs.RootElement) });
        typeof(Bridge).GetMethod("Handle", flags)!.Invoke(null, new object[] { new Request(106, "reload_boundary", releaseArgs.RootElement) });
        Check(!Bridge.Frozen && !Bridge.OwnsInput, "Release retained menu freeze or input capture");
        typeof(UserIO).GetProperty("Saving", flags)!.SetValue(null, true);
        typeof(Bridge).GetMethod("Handle", flags)!.Invoke(null, new object[] { new Request(107, "reload_boundary", acquireArgs.RootElement) });
        using var busyReply = System.Text.Json.JsonDocument.Parse(received!);
        Check(!busyReply.RootElement.GetProperty("acquired").GetBoolean() && !Bridge.Frozen,
            "Acquisition froze a pending save before it could finish");
        typeof(UserIO).GetProperty("Saving", flags)!.SetValue(null, false);
    }
    Scene(Level());
    Check(ReloadBoundary.Capture().mode == "replace", "Level failed native replacement policy");
    Scene((LevelLoader)RuntimeHelpers.GetUninitializedObject(typeof(LevelLoader)));
    Check(ReloadBoundary.Capture().mode == "wait" && !Bridge.CanReload(), "Loader was allowed to reload");

    // An image observation in a freely running menu is answered for the frame
    // this tick advances to (never with a stale-frame error), and an unanswered
    // image holds the next idle advance until its draw.
    Scene((Overworld)RuntimeHelpers.GetUninitializedObject(typeof(Overworld)));
    typeof(Bridge).GetField("job", flags)!.SetValue(null, null);
    var menuRenders = (System.Collections.IList)typeof(Bridge).GetField("PendingRenders", flags)!.GetValue(null)!;
    var menuDeferred = (System.Collections.IList)typeof(Bridge).GetField("DeferredObservations", flags)!.GetValue(null)!;
    menuRenders.Clear(); received = null;
    using (var observeArgs = System.Text.Json.JsonDocument.Parse("{\"image\":true}")) {
        typeof(Bridge).GetMethod("Handle", flags)!.Invoke(null, new object[] { new Request(240, "observe", observeArgs.RootElement.Clone()) });
    }
    Check(received == null && menuRenders.Count == 0 && menuDeferred.Count == 1 && !Bridge.CanReload(),
        "Menu image observation was answered for a frame the same tick replaces");
    long menuFrame = Bridge.Frame;
    int menuUpdates = 0;
    typeof(Bridge).GetMethod("NormalTick", flags)!.Invoke(null, new object[] { (Action)(() => menuUpdates++) });
    typeof(Bridge).GetMethod("FlushDeferredObservations", flags)!.Invoke(null, null);
    Check(menuUpdates == 1 && Bridge.Frame == menuFrame + 1 && menuDeferred.Count == 0 && menuRenders.Count == 1,
        "Deferred menu observation was not queued for the advanced frame");
    var menuRenderFrame = menuRenders[0]!.GetType().GetProperty("Frame")!;
    Check((long)menuRenderFrame.GetValue(menuRenders[0])! == Bridge.Frame, "Menu image belongs to a stale frame");
    // A draw skipped before the next update (fixed-step catch-up) must not let an idle advance invalidate it.
    typeof(Bridge).GetMethod("NormalTick", flags)!.Invoke(null, new object[] { (Action)(() => menuUpdates++) });
    Check(menuUpdates == 2 && Bridge.Frame == menuFrame + 1, "Idle menu advanced past an unanswered image");
    // A frame is held once: replies that keep arriving for it cannot starve the menu.
    typeof(Bridge).GetMethod("NormalTick", flags)!.Invoke(null, new object[] { (Action)(() => menuUpdates++) });
    Check(menuUpdates == 3 && Bridge.Frame == menuFrame + 2, "Unanswered images froze a running menu");
    menuRenders.Clear();
    typeof(Bridge).GetMethod("NormalTick", flags)!.Invoke(null, new object[] { (Action)(() => menuUpdates++) });
    Check(menuUpdates == 4 && Bridge.Frame == menuFrame + 3, "Answered image kept the menu frozen");
    Console.WriteLine("PASS: running-menu image observations answer the advanced frame; an unanswered image holds one idle frame, never more");

    // OBS launched while the game is held has no picture until the game presents again. Frames that would be recorded
    // wait for it, held ticks keep presenting, and a capture that never comes does not hold the game for good.
    {
        var replies = new List<string>();
        int suppressed = 0;
        using var clockSend = new Hook(typeof(ClockServer).GetMethod("Send", flags)!, (Action<string>)(line => replies.Add(line)));
        using var suppressDraw = new Hook(typeof(Microsoft.Xna.Framework.Game).GetMethod("SuppressDraw", flags)!,
            (Action<Microsoft.Xna.Framework.Game>)(_ => suppressed++));
        FieldInfo Private(string name) => typeof(Bridge).GetField(name, flags)!;
        Private("job").SetValue(null, null);
        Private("lockstepEngaged").SetValue(null, true);
        object? limit = Private("CaptureWaitMs")?.GetValue(null);
        bool Advanced(string status, int sincePresentMs = 12) {
            ClockServer.PluginStatus = status;
            ((System.Diagnostics.Stopwatch)Private("SincePresent").GetValue(null)!).Restart();
            Thread.Sleep(sincePresentMs);
            replies.Clear(); suppressed = 0;
            long before = Bridge.Frame;
            typeof(Bridge).GetMethod("LockstepTick", flags)!.Invoke(null, new object[] { (Action)(() => { }) });
            Private("pendingAck").SetValue(null, null);
            return Bridge.Frame != before;
        }
        const string Missing = "{\"state\":\"recording\",\"capture\":false}", Ready = "{\"state\":\"recording\",\"capture\":true}";
        try {
            Scene((LevelLoader)RuntimeHelpers.GetUninitializedObject(typeof(LevelLoader)));     // a loader wants a frame on every tick
            Check(!Advanced(Missing) && replies.SequenceEqual(new[] { "N 1" }) && suppressed == 0,
                "A recorded frame advanced before OBS had the game picture, or the held tick did not present");
            Check(!Advanced(Missing, 0) && suppressed == 1, "Waiting presents ignored the capture hook's copy interval");
            Check(Advanced(Ready), "The game stayed held after OBS got the picture");
            foreach (string unknown in new[] { "{\"state\":\"recording\",\"capture\":null}", "{\"state\":\"recording\"}", "not json" })
                Check(Advanced(unknown), "A plugin that reports no capture state held the game: " + unknown);
            Private("<RecordOnlyChapters>k__BackingField").SetValue(null, true);
            Check(Advanced(Missing), "Frames outside the recorded chapter waited for the picture");
            Private("<RecordOnlyChapters>k__BackingField").SetValue(null, false);

            Scene(Level());                                                                     // frozen: no frame is wanted
            Check(!Advanced(Ready) && suppressed == 1, "A held tick redrew although OBS has the picture");
            Check(!Advanced(Missing) && suppressed == 0, "A held tick did not present for the missing picture");

            Scene((LevelLoader)RuntimeHelpers.GetUninitializedObject(typeof(LevelLoader)));
            Private("CaptureWaitMs").SetValue(null, 0d);
            Check(Advanced(Missing) && (bool)Private("captureWaitExpired").GetValue(null)!, "A capture that never comes held the game past the limit");
            Private("CaptureWaitMs").SetValue(null, limit);
            Check(Advanced(Missing), "The wait started over on the next frame");
            Check(Advanced(Ready) && !(bool)Private("captureWaitExpired").GetValue(null)! && !Advanced(Missing),
                "Losing the picture again did not start a new wait");
        } finally {
            Private("CaptureWaitMs")?.SetValue(null, limit);
            Private("<RecordOnlyChapters>k__BackingField").SetValue(null, false);
            Private("lockstepEngaged").SetValue(null, false);
            ClockServer.PluginStatus = null;
        }
    }
    Console.WriteLine("PASS: recorded frames wait for the OBS game picture while held ticks keep presenting; old plugins, unrecorded frames and the time limit do not wait");

    // A refused record start (duplicate start, chapter recording without game
    // audio) must leave the recording that is still running exactly as it was.
    using (var clockConnected = new Hook(typeof(ClockServer).GetProperty("Connected")!.GetGetMethod()!, (Func<bool>)(() => true))) {
        var recAudioFull = typeof(RecordingAudio).GetField("full", flags)!;
        object? recPriorFull = recAudioFull.GetValue(null);
        string[] recFields = { "<RecordOnlyChapters>k__BackingField", "<RecordingChapterActive>k__BackingField",
            "recordingHasFrame", "recordingNrt", "recordingSid", "recordingSide" };
        object?[] recRunning = { true, true, true, true, "Celeste/1-ForsakenCity", "A" };
        try {
            for (int i = 0; i < recFields.Length; i++) typeof(Bridge).GetField(recFields[i], flags)!.SetValue(null, recRunning[i]);
            recAudioFull.SetValue(null, RuntimeHelpers.GetUninitializedObject(recAudioFull.FieldType));
            foreach (string recStart in new[] {
                    "{\"action\":\"start\",\"audio_source\":\"game_nrt\",\"chapter_only\":true}",
                    "{\"action\":\"start\",\"audio_source\":\"obs_mix\",\"chapter_only\":false}",
                    "{\"action\":\"start\",\"audio_source\":\"obs_mix\",\"chapter_only\":true}" }) {
                using var recStartArgs = System.Text.Json.JsonDocument.Parse(recStart);
                bool recRefused = false;
                try {
                    typeof(Bridge).GetMethod("Handle", flags)!.Invoke(null, new object[] { new Request(250, "record", recStartArgs.RootElement) });
                } catch (TargetInvocationException e) when (e.InnerException is InvalidOperationException) { recRefused = true; }
                Check(recRefused && RecordingAudio.Enabled, "Duplicate or invalid record start was accepted: " + recStart);
                for (int i = 0; i < recFields.Length; i++)
                    Check(object.Equals(typeof(Bridge).GetField(recFields[i], flags)!.GetValue(null), recRunning[i]),
                        "Refused record start rewrote " + recFields[i] + ": " + recStart);
            }
            recAudioFull.SetValue(null, null);
            using var recInvalid = System.Text.Json.JsonDocument.Parse("{\"action\":\"start\",\"audio_source\":\"obs_mix\",\"chapter_only\":true}");
            bool recInvalidRefused = false;
            try {
                typeof(Bridge).GetMethod("Handle", flags)!.Invoke(null, new object[] { new Request(251, "record", recInvalid.RootElement) });
            } catch (TargetInvocationException e) when (e.InnerException is InvalidOperationException) { recInvalidRefused = true; }
            Check(recInvalidRefused && (bool)typeof(Bridge).GetField("recordingHasFrame", flags)!.GetValue(null)!,
                "Chapter recording without game audio changed recording state before refusing");

            // The first chapter frame reseeds recording audio inside Celeste.Update:
            // a failure there is reported through hello, never thrown into the game loop.
            typeof(Bridge).GetField("recordingHasFrame", flags)!.SetValue(null, false);
            typeof(Bridge).GetField("recordingAudioFailure", flags)!.SetValue(null, null);
            // An unconstructed mixer makes RecordingAudio.Stop throw, like a broken FMOD teardown.
            recAudioFull.SetValue(null, RuntimeHelpers.GetUninitializedObject(recAudioFull.FieldType));
            typeof(Bridge).GetMethod("BeginCapturedFrame", flags)!.Invoke(null, null);
            Check((bool)typeof(Bridge).GetField("recordingHasFrame", flags)!.GetValue(null)! &&
                typeof(Bridge).GetField("recordingAudioFailure", flags)!.GetValue(null) is string,
                "Failed chapter-audio reseed escaped the game loop or went unreported");
        } finally {
            recAudioFull.SetValue(null, recPriorFull);
            object?[] recIdle = { false, false, false, false, null, null };
            for (int i = 0; i < recFields.Length; i++) typeof(Bridge).GetField(recFields[i], flags)!.SetValue(null, recIdle[i]);
            typeof(Bridge).GetField("recordingAudioFailure", flags)!.SetValue(null, null);
        }
    }
    Console.WriteLine("PASS: refused record starts keep the running recording's state; a failed chapter-audio reseed is reported, not thrown");
    typeof(Bridge).GetProperty("Active", flags)!.SetValue(null, false);
}
Console.WriteLine("PASS: save waits halt scenes without consuming/recording input; nullable menu/entry identity and short maintenance freeze transfer verified");
Console.WriteLine("PASS: production normal/lockstep loading ticks freeze at first chapter scene, preserve input plan and loading accounting");
Console.WriteLine("PASS: reload_ready stops LevelLoader/LevelExit/OverworldLoader to Level/AreaComplete/Overworld before consuming confirmation in normal and lockstep ticks");

// Install production hooks on both actual PICO-8 entry methods. The blocked path
// uses the original methods, with no substituted interaction/cutscene callback.
typeof(Hooks).GetMethod("InstallPico8Guard", flags)!.Invoke(null, null);
Check(Hooks.Pico8GuardAvailable, "PICO-8 entry hooks unavailable");
var console = (PicoConsole)RuntimeHelpers.GetUninitializedObject(typeof(PicoConsole));
var main = (OuiMainMenu)RuntimeHelpers.GetUninitializedObject(typeof(OuiMainMenu));
var interact = typeof(PicoConsole).GetMethod("OnInteract", flags)!;
var menuEntry = typeof(OuiMainMenu).GetMethod("OnPico8", flags)!;
foreach (bool fromConsole in new[] { true, false }) {
    var level = Level(); level.PauseLock = false; Scene(level);
    var job = Job(); job.NextInput(); main.Focused = true;
    Settings.Instance.Pico8OnMainMenu = false;
    typeof(Bridge).GetProperty("Active", flags)!.SetValue(null, true);
    if (fromConsole) interact.Invoke(console, new object?[] { null });
    else menuEntry.Invoke(main, null);
    Check(job.StopReason == "unsupported_scene_blocked" && !job.AllowNextInput(), "PICO entry did not stop plan");
    Check(ReferenceEquals(Engine.Scene, level) && !level.PauseLock && main.Focused &&
        !(bool)typeof(PicoConsole).GetField("talking", flags)!.GetValue(console)! &&
        !Settings.Instance.Pico8OnMainMenu, "PICO entry applied side effects before refusal");
    using var buffer = new MemoryStream();
    using (var writer = new System.Text.Json.Utf8JsonWriter(buffer)) {
        writer.WriteStartObject(); job.WriteResult(writer); writer.WriteEndObject();
    }
    using var result = System.Text.Json.JsonDocument.Parse(buffer.ToArray());
    Check(result.RootElement.GetProperty("consumed").GetInt32() == 1 &&
        result.RootElement.GetProperty("block").GetProperty("action").GetString() == "enter_pico8",
        "PICO block response lost accounting or reason");
    Console.WriteLine("PICO_BLOCK_JSON:" + System.Text.Encoding.UTF8.GetString(buffer.ToArray()));
}
// The manual console path with talking=true is a safe native no-op. It must
// bypass the guard both when inactive and when no action is pending.
typeof(PicoConsole).GetField("talking", flags)!.SetValue(console, true);
var manualJob = Job();
typeof(Bridge).GetProperty("Active", flags)!.SetValue(null, false);
interact.Invoke(console, new object?[] { null });
Check(manualJob.StopReason == null, "Inactive bridge blocked manual console");
// Stop manual menu entry at the external audio boundary, before graphics/wipes.
int menuAudio = 0;
using (var audioProbe = new Hook(typeof(Audio).GetMethod("Play", new[] { typeof(string) })!,
        (Func<string, FMOD.Studio.EventInstance>)(_ => { menuAudio++; throw new InvalidOperationException("manual menu reached audio"); }))) {
    try { menuEntry.Invoke(main, null); }
    catch (TargetInvocationException e) when (e.InnerException?.Message == "manual menu reached audio") { }
    Check(menuAudio == 1 && manualJob.StopReason == null, "Inactive bridge blocked manual main-menu entry");
}
typeof(Bridge).GetProperty("Active", flags)!.SetValue(null, true);
typeof(Bridge).GetField("job", flags)!.SetValue(null, null);
Check(Bridge.AllowPico8Entry(), "Idle bridge blocked manual menu");
interact.Invoke(console, new object?[] { null });
typeof(Bridge).GetProperty("Active", flags)!.SetValue(null, false);
Console.WriteLine("PASS: both native PICO-8 entry hooks stop before side effects, preserve plan accounting and manual control");

// Exercise the real StepJob boundary with only the external mixer resource faked.
Scene((Scene)RuntimeHelpers.GetUninitializedObject(typeof(Scene)));
var fullMixer=typeof(RecordingAudio).GetField("full",flags)!;
var oldMixer=fullMixer.GetValue(null);
var onlyChapters=typeof(Bridge).GetField("<RecordOnlyChapters>k__BackingField",flags)!;
var oldOnly=onlyChapters.GetValue(null);
try {
    onlyChapters.SetValue(null,true);
    fullMixer.SetValue(null,RuntimeHelpers.GetUninitializedObject(fullMixer.FieldType));
    var chapterJob=new StepJob(220,new(){InputFrame.Parse("C"),InputFrame.Parse("R")},Array.Empty<string>(),1,false,"level",new SnapshotOptions(),false);
    chapterJob.NextInput();
    chapterJob.NoteScene((IntroVignette)RuntimeHelpers.GetUninitializedObject(typeof(IntroVignette)));
    chapterJob.NoteScene((OverworldLoader)RuntimeHelpers.GetUninitializedObject(typeof(OverworldLoader)));
    Check(chapterJob.StopReason==null,"Outgoing loader prematurely closed the chapter");
    chapterJob.NoteScene((Overworld)RuntimeHelpers.GetUninitializedObject(typeof(Overworld)));
    Check(chapterJob.StopReason=="recording_boundary" && !chapterJob.AllowNextInput(),"Compound input crossed the recording boundary");
    fullMixer.SetValue(null,null);
    var noRecord=new StepJob(221,new(){InputFrame.Parse("C"),InputFrame.Parse("R")},Array.Empty<string>(),1,false,"level",new SnapshotOptions(),false);
    noRecord.NoteScene((IntroVignette)RuntimeHelpers.GetUninitializedObject(typeof(IntroVignette)));
    noRecord.NoteScene((Overworld)RuntimeHelpers.GetUninitializedObject(typeof(Overworld)));
    Check(noRecord.StopReason==null,"Stopped recording left chapter-boundary interception active");
} finally { fullMixer.SetValue(null,oldMixer);onlyChapters.SetValue(null,oldOnly); }
Console.WriteLine("PASS: recording boundary preserves outgoing loaders, truncates compound input, and releases no-record play");

// Native Session counters are the accounting source, while death events still
// describe physical transitions. Do not turn save-and-quit into a death stop.
System.Text.Json.JsonElement DeathResult(StepJob step) {
    using var buffer = new MemoryStream();
    using (var writer = new System.Text.Json.Utf8JsonWriter(buffer)) {
        writer.WriteStartObject(); step.WriteResult(writer); writer.WriteEndObject();
    }
    using var doc = System.Text.Json.JsonDocument.Parse(buffer.ToArray());
    return doc.RootElement.Clone();
}
StepJob DeathJob() => new(300, new() { InputFrame.Neutral, InputFrame.Neutral, InputFrame.Neutral },
    new[] { "death" }, 1, false, "level", new SnapshotOptions(), false);
Player DeathPlayer(Level level) {
    var player = (Player)RuntimeHelpers.GetUninitializedObject(typeof(Player));
    level.Tracker.Entities[typeof(Player)].Add(player);
    return player;
}
var deathLevel = Level(); Scene(deathLevel);
deathLevel.Session.Deaths = 7;
var retryPlayer = DeathPlayer(deathLevel);
var retryJob = DeathJob(); retryJob.NextInput();
deathLevel.Session.Deaths++;
deathLevel.Tracker.Entities[typeof(Player)].Clear(); // Native Die removes the player before AfterFrame.
retryJob.AfterFrame(100);
var retryResult = DeathResult(retryJob);
Check(retryResult.GetProperty("registeredDeaths").GetInt32() == 1, "Menu retry death was lost after player removal");
Check(retryJob.StopReason == null, "Stat accounting changed missing-player transition behavior");
Scene(deathLevel);
var naturalPlayer = DeathPlayer(deathLevel);
var naturalJob = DeathJob(); naturalJob.NextInput();
deathLevel.Session.Deaths++; naturalPlayer.Dead = true;
naturalJob.AfterFrame(101);
var naturalResult = DeathResult(naturalJob);
Check(naturalResult.GetProperty("registeredDeaths").GetInt32() == 1 &&
    naturalResult.GetProperty("events").EnumerateArray().Count(e => e.GetProperty("type").GetString() == "death") == 1 &&
    naturalJob.StopReason == "death", "Natural death lost its count or physical stop");
var resumeJob = DeathJob(); resumeJob.NextInput(); resumeJob.AfterFrame(102);
Check(DeathResult(resumeJob).GetProperty("registeredDeaths").GetInt32() == 0, "New action recounted existing deaths");
naturalPlayer.Dead = false;
var nonstatJob = DeathJob(); nonstatJob.NextInput(); naturalPlayer.Dead = true; nonstatJob.AfterFrame(103);
Check(DeathResult(nonstatJob).GetProperty("registeredDeaths").GetInt32() == 0 && nonstatJob.StopReason == "death",
    "Non-statistical death must preserve the stop without adding to HUD deaths");
var quitJob = DeathJob(); quitJob.NextInput(); deathLevel.Session.Deaths++;
Scene((Scene)RuntimeHelpers.GetUninitializedObject(typeof(Scene))); quitJob.AfterFrame(104);
var quitResult = DeathResult(quitJob);
Check(quitResult.GetProperty("registeredDeaths").GetInt32() == 1 && quitJob.StopReason == null &&
    !quitResult.GetProperty("events").EnumerateArray().Any(e => e.GetProperty("type").GetString() == "death"),
    "Save-and-quit lost the departing Session count or introduced a death stop");
Scene(deathLevel);
var changedJob = DeathJob(); changedJob.NextInput(); deathLevel.Session.Deaths++;
var newDeathLevel = Level(); newDeathLevel.Session.Deaths = 50; Scene(newDeathLevel); changedJob.AfterFrame(105);
changedJob.NextInput(); newDeathLevel.Session.Deaths++; changedJob.AfterFrame(106);
Check(DeathResult(changedJob).GetProperty("registeredDeaths").GetInt32() == 2,
    "Session replacement lost the departing increment or counted incoming history");
var resetJob = DeathJob(); resetJob.NextInput(); newDeathLevel.Session.Deaths = 0; resetJob.AfterFrame(107);
resetJob.NextInput(); newDeathLevel.Session.Deaths = 2; resetJob.AfterFrame(108);
Check(DeathResult(resetJob).GetProperty("registeredDeaths").GetInt32() == 2, "Counter reset lost subsequent deaths");
Scene((Scene)RuntimeHelpers.GetUninitializedObject(typeof(Scene)));
var loadingDeathJob = DeathJob();
var loadedDeathLevel = Level(); loadedDeathLevel.Session.Deaths = 9; Scene(loadedDeathLevel);
loadingDeathJob.NextInput(); loadedDeathLevel.Session.Deaths++; loadingDeathJob.AfterFrame(109);
Check(DeathResult(loadingDeathJob).GetProperty("registeredDeaths").GetInt32() == 1,
    "First input after loading lost a death or counted historical deaths");
Console.WriteLine("PASS: real StepJob counts retry, natural death, save-and-quit, non-statistical death, Session replacement/reset and action baselines without changing stops");
GC.KeepAlive(callbackEffects); // Keep external-effect detours installed through every native menu check.

sealed class ProbeButton(string label, Action onConfirm) : TextMenu.Button(label) {
    public override void ConfirmPressed() => onConfirm();
}

sealed class RetryReceiver(Action action, RetryReceiver? receiver = null, bool useSelf = false) {
    private readonly Action continuation = action;
    public void Invoke() => receiver!.continuation();
    public void InvokeMerged() => (useSelf ? this : receiver!).continuation();
}

sealed class MutatingRetryReceiver(Action action) {
    private Action continuation = action;
    public void Invoke() {
        continuation = () => throw new Exception("New callback ran");
        continuation();
    }
}

struct ValueRetryReceiver(Action action, ValueRetryReceiver[]? receiver = null) {
    private Action continuation = action;
    public void Invoke() {
        this = receiver![0];
        continuation();
    }
}

delegate bool TestToken(int timeout, out long token);
