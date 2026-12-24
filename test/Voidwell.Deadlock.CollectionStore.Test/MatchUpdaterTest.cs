using System.Text.Json;
using Voidwell.Deadlock.Collections;
using Voidwell.Deadlock.Collections.Models;
using Voidwell.Deadlock.CollectionStore.StoreUpdater;
using Xunit;

namespace Voidwell.Deadlock.CollectionStore.Test;

public class MatchUpdaterTest
{
    private static readonly DateTime _now = new(2026, 12, 25, 12, 0, 0, DateTimeKind.Utc);
    private static readonly TimeSpan _sweepInterval = TimeSpan.FromHours(24);

    [Fact]
    public void IsSweepDue_FirstRun_Sweeps()
    {
        Assert.True(MatchUpdater.IsSweepDue(_now, null, null, _sweepInterval));
    }

    [Fact]
    public void IsSweepDue_RecentRunAndSweep_DoesNotSweep()
    {
        Assert.False(MatchUpdater.IsSweepDue(_now, _now.AddMinutes(-5), _now.AddHours(-3), _sweepInterval));
    }

    [Fact]
    public void IsSweepDue_SweepIntervalPassed_Sweeps()
    {
        Assert.True(MatchUpdater.IsSweepDue(_now, _now.AddMinutes(-5), _now.AddHours(-24), _sweepInterval));
    }

    [Fact]
    public void IsSweepDue_GapLongerThanRecentlyFetchedWindow_Sweeps()
    {
        Assert.True(MatchUpdater.IsSweepDue(_now, _now.AddMinutes(-11), _now.AddHours(-3), _sweepInterval));
    }

    [Fact]
    public void RecentlyFetchedMatch_ParsesNumericModesAndUnixStartTime()
    {
        const string json = """
            [{"match_id": 160276521, "start_time": 1798149073, "duration_s": 2235, "match_mode": 4, "game_mode": 1,
              "average_badge": null, "players": [{"account_id": 877789455}]},
             {"match_id": 160276522, "start_time": 1798149080, "duration_s": 600, "match_mode": 1, "game_mode": 4, "players": []}]
            """;

        var matches = JsonSerializer.Deserialize<List<RecentlyFetchedMatchModel>>(json, AssetsClient.JsonOptions)!;

        Assert.Equal(160276521, matches[0].MatchId);
        Assert.Equal(1798149073, matches[0].StartTime);
        Assert.True(matches[0].IsStored);
        Assert.False(matches[1].IsStored);
    }
}
