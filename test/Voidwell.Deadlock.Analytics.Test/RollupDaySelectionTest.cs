using Xunit;

namespace Voidwell.Deadlock.Analytics.Test;

public class RollupDaySelectionTest
{
    private static readonly DateOnly _day1 = new(2026, 12, 20);
    private static readonly DateOnly _day2 = new(2026, 12, 21);
    private static readonly DateOnly _day3 = new(2026, 12, 22);

    [Fact]
    public void SelectDaysToRebuild_DayWithoutRollups_IsRebuilt()
    {
        var days = RollupService.SelectDaysToRebuild(Counts((_day1, 1000)), Counts(), _day1, _day1, 1);

        Assert.Equal([_day1], days);
    }

    [Fact]
    public void SelectDaysToRebuild_DayWithoutMatches_IsSkipped()
    {
        var days = RollupService.SelectDaysToRebuild(Counts(), Counts((_day1, 1000)), _day1, _day1, 1);

        Assert.Empty(days);
    }

    [Fact]
    public void SelectDaysToRebuild_ChangeAtOrBelowThreshold_IsSkipped()
    {
        var days = RollupService.SelectDaysToRebuild(Counts((_day1, 1010)), Counts((_day1, 1000)), _day1, _day1, 1);

        Assert.Empty(days);
    }

    [Fact]
    public void SelectDaysToRebuild_ChangeAboveThreshold_IsRebuilt()
    {
        var days = RollupService.SelectDaysToRebuild(Counts((_day1, 1011)), Counts((_day1, 1000)), _day1, _day1, 1);

        Assert.Equal([_day1], days);
    }

    [Fact]
    public void SelectDaysToRebuild_FewerMatchesThanRolledUp_IsRebuilt()
    {
        var days = RollupService.SelectDaysToRebuild(Counts((_day1, 900)), Counts((_day1, 1000)), _day1, _day1, 1);

        Assert.Equal([_day1], days);
    }

    [Fact]
    public void SelectDaysToRebuild_OnlyChangedDaysInRange_InDayOrder()
    {
        var matches = Counts((_day1, 1000), (_day2, 1500), (_day3, 40));
        var rolledUp = Counts((_day1, 1000), (_day2, 1000));

        var days = RollupService.SelectDaysToRebuild(matches, rolledUp, _day1, _day3, 1);

        Assert.Equal([_day2, _day3], days);
    }

    private static Dictionary<DateOnly, long> Counts(params (DateOnly Day, long Matches)[] counts)
    {
        return counts.ToDictionary(a => a.Day, a => a.Matches);
    }
}
