using PalPark.Engine;
using Xunit;

namespace PalPark.Tests;

/// <summary>
/// Locates the save files the suite runs against. They are personal saves, so `fixtures/` is
/// gitignored and a fresh clone has none.
///
/// Every lookup here SKIPS the calling test when the save it needs is absent, which is why the
/// fixture-gated tests carry [SkippableFact]/[SkippableTheory]. The earlier form was a bare
/// `if (path is null) return;`, and xunit reports a bare return as PASSED -- so a clone with no
/// fixtures showed a green suite that had asserted nothing. A skip says so out loud.
///
/// Which saves buy which coverage is listed in palpark/README.md.
/// </summary>
static class Fixtures
{
    public static string Dir =>
        Path.GetFullPath(Path.Combine(AppContext.BaseDirectory, "../../../../fixtures"));

    /// <summary>Everything in the fixture dir, including non-saves (ROM-status json etc).</summary>
    public static IEnumerable<string> All() =>
        Directory.Exists(Dir) ? Directory.EnumerateFiles(Dir) : [];

    /// <summary>Only the files PKHeX will accept as a save.</summary>
    public static IEnumerable<string> Saves() => All().Where(SaveIO.LooksLikeSave);

    public static string? Find(string contains) =>
        All().FirstOrDefault(f => Path.GetFileName(f).Contains(contains, StringComparison.OrdinalIgnoreCase));

    /// <summary>The save whose filename contains <paramref name="contains"/>; skips the test if absent.</summary>
    public static string Require(string contains)
    {
        var path = Find(contains);
        Skip.If(path is null, $"needs a save matching \"{contains}\" in palpark/fixtures/ (personal saves, not in the repo)");
        return path!;
    }

    /// <summary>The first save matching <paramref name="predicate"/>; skips the test if there is none.
    /// <paramref name="described"/> is the human half of the skip message ("a save with a box mon").</summary>
    public static string RequireSave(Func<string, bool> predicate, string described)
    {
        var path = Saves().FirstOrDefault(predicate);
        Skip.If(path is null, $"needs {described} in palpark/fixtures/ (personal saves, not in the repo)");
        return path!;
    }
}
