using System.Runtime.CompilerServices;
using PalPark.Engine;

namespace PalPark.Tests;

/// <summary>Test-wide policy: fixture saves live in temp dirs, not the on-device sandbox,
/// so the locked-by-default census policy would refuse every write op. Tests opt every
/// region into writable; GuardTests exercises the lock explicitly via SQL.</summary>
static class TestPolicy
{
    [ModuleInitializer]
    public static void Init() => Census.DefaultWritable = _ => true;
}
