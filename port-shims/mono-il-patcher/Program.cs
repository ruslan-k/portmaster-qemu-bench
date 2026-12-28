// Transactional Mono.Cecil IL patcher template for Unity Mono / FNA ports (MIT License).
// Usage:
//   dotnet run --project port-shims/mono-il-patcher -- \
//     --dll /path/to/Assembly-CSharp.dll --type Game.SteamBridge --method Init \
//     --action ret-false [--params 0] [--dry-run]
//   dotnet run --project port-shims/mono-il-patcher -- --dll /path/to/Assembly-CSharp.dll --revert
using System.Globalization;
using System.Text.Json;
using Mono.Cecil;
using Mono.Cecil.Cil;

static int Fail(string msg)
{
    Console.WriteLine(JsonSerializer.Serialize(new { ok = false, error = msg }));
    return 1;
}

var opts = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
var flags = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
for (int i = 0; i < args.Length; i++)
{
    var a = args[i];
    if (a is "--dry-run" or "--revert") { flags.Add(a); continue; }
    if (a.StartsWith("--") && i + 1 < args.Length) { opts[a] = args[++i]; continue; }
}

if (!opts.TryGetValue("--dll", out var dllPath) || string.IsNullOrWhiteSpace(dllPath))
    return Fail("--dll is required");
dllPath = Path.GetFullPath(dllPath);
var origPath = dllPath + ".orig";

if (flags.Contains("--revert"))
{
    if (!File.Exists(origPath)) return Fail($"Backup not found: {origPath}");
    if (!flags.Contains("--dry-run"))
        File.Copy(origPath, dllPath, overwrite: true);
    Console.WriteLine(JsonSerializer.Serialize(new { ok = true, reverted = true, dry_run = flags.Contains("--dry-run"), dll = dllPath }));
    return 0;
}

if (!File.Exists(dllPath)) return Fail($"DLL not found: {dllPath}");
if (!opts.TryGetValue("--type", out var typeName) || !opts.TryGetValue("--method", out var methodName) || !opts.TryGetValue("--action", out var action))
    return Fail("--type, --method, and --action (ret-void|ret-true|ret-false|ret-zero|ret-int:N|ret-float:F|nop-call:Substr) are required");

int? paramCount = opts.TryGetValue("--params", out var pStr) && int.TryParse(pStr, out var pc) ? pc : null;
bool dryRun = flags.Contains("--dry-run");

var resolver = new DefaultAssemblyResolver();
resolver.AddSearchDirectory(Path.GetDirectoryName(dllPath)!);
var rp = new ReaderParameters { AssemblyResolver = resolver, ReadWrite = false, InMemory = true };

using var asm = AssemblyDefinition.ReadAssembly(dllPath, rp);
var targetType = asm.MainModule.GetTypes().FirstOrDefault(t => t.FullName == typeName || t.Name == typeName);
if (targetType is null) return Fail($"Type not found: {typeName}");

var methods = targetType.Methods
    .Where(m => m.Name == methodName && m.HasBody && (!paramCount.HasValue || m.Parameters.Count == paramCount.Value))
    .ToList();
if (methods.Count == 0) return Fail($"Method not found (or has no IL body): {typeName}::{methodName}");
if (methods.Count > 1) return Fail($"Ambiguous overload ({methods.Count} matches) for {typeName}::{methodName}; specify --params <N>");

var m = methods[0];
var il = m.Body.GetILProcessor();
int changedInsns = 0;

if (action.StartsWith("nop-call:", StringComparison.OrdinalIgnoreCase))
{
    var needle = action["nop-call:".Length..];
    foreach (var ins in m.Body.Instructions.ToList())
    {
        if ((ins.OpCode == OpCodes.Call || ins.OpCode == OpCodes.Callvirt) &&
            ins.Operand is MethodReference mr &&
            mr.FullName.Contains(needle, StringComparison.OrdinalIgnoreCase))
        {
            if (mr.Parameters.Count > 0 || mr.ReturnType.FullName != "System.Void")
                return Fail($"nop-call only supports void 0-arg calls safely; matched '{mr.FullName}'");
            ins.OpCode = OpCodes.Nop;
            ins.Operand = null;
            changedInsns++;
        }
    }
    if (changedInsns == 0) return Fail($"No matching 0-arg void call '{needle}' in {m.FullName}");
}
else
{
    m.Body.ExceptionHandlers.Clear();
    m.Body.Variables.Clear();
    m.Body.Instructions.Clear();
    switch (action.ToLowerInvariant())
    {
        case "ret-void":
            il.Append(il.Create(OpCodes.Ret));
            break;
        case "ret-true":
            il.Append(il.Create(OpCodes.Ldc_I4_1));
            il.Append(il.Create(OpCodes.Ret));
            break;
        case "ret-false":
        case "ret-zero":
            il.Append(il.Create(OpCodes.Ldc_I4_0));
            il.Append(il.Create(OpCodes.Ret));
            break;
        default:
            if (action.StartsWith("ret-int:", StringComparison.OrdinalIgnoreCase) &&
                int.TryParse(action["ret-int:".Length..], NumberStyles.Integer, CultureInfo.InvariantCulture, out var iv))
            {
                il.Append(il.Create(OpCodes.Ldc_I4, iv));
                il.Append(il.Create(OpCodes.Ret));
            }
            else if (action.StartsWith("ret-float:", StringComparison.OrdinalIgnoreCase) &&
                     float.TryParse(action["ret-float:".Length..], NumberStyles.Float, CultureInfo.InvariantCulture, out var fv))
            {
                il.Append(il.Create(OpCodes.Ldc_R4, fv));
                il.Append(il.Create(OpCodes.Ret));
            }
            else
            {
                return Fail($"Unsupported --action: {action}");
            }
            break;
    }
    changedInsns = m.Body.Instructions.Count;
}

if (!dryRun)
{
    if (!File.Exists(origPath)) File.Copy(dllPath, origPath, overwrite: false);
    var tmpPath = dllPath + ".pm_il_tmp";
    asm.Write(tmpPath);
    File.Move(tmpPath, dllPath, overwrite: true);
}

Console.WriteLine(JsonSerializer.Serialize(new
{
    ok = true,
    dry_run = dryRun,
    dll = dllPath,
    backup = origPath,
    method = m.FullName,
    action,
    changed_instructions = changedInsns,
}));
return 0;
