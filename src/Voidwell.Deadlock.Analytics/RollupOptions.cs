namespace Voidwell.Deadlock.Analytics;

public class RollupOptions
{
    /// <summary>
    /// Minutes between rollup runs.
    /// </summary>
    public int RollupIntervalMinutes { get; set; } = 60;

    /// <summary>
    /// How many of the newest days with matches each run checks. Matches reach the database long after they are played
    /// (almost all within 9 days), so these days keep changing.
    /// </summary>
    public int RollupLookbackDays { get; set; } = 10;

    /// <summary>
    /// A checked day is rebuilt when its number of matches differs from the number in its rollups by more than this
    /// percentage. Rebuilding a full day takes minutes, so a few late matches wait until enough have arrived.
    /// </summary>
    public double RollupMinChangePercent { get; set; } = 1;
}
