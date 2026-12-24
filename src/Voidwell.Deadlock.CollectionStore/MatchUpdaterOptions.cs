namespace Voidwell.Deadlock.CollectionStore;

public class MatchUpdaterOptions
{
    /// <summary>
    /// Minutes between update runs. Each run reads the matches the API fetched in the last 10 minutes, so this must stay
    /// under 10 for runs to overlap; a longer gap is covered by a sweep.
    /// </summary>
    public int MatchUpdateIntervalMinutes { get; set; } = 5;

    /// <summary>
    /// Hours between sweeps. A sweep lists every match that started in the last <see cref="MatchUpdateSweepDays"/> days and
    /// stores the ones that are missing. It is the backstop for matches the regular runs could not see, for example while
    /// the app was down. A sweep also runs whenever more than 10 minutes passed since the last successful run.
    /// </summary>
    public int MatchUpdateSweepIntervalHours { get; set; } = 24;

    /// <summary>
    /// How far back a sweep looks. Matches reach the API late: about a third more than a day after they start, and almost all
    /// within 9 days.
    /// </summary>
    public int MatchUpdateSweepDays { get; set; } = 10;

    /// <summary>
    /// Matches fetched, with their players, items and stats, per API request.
    /// </summary>
    public int MatchUpdateBatchSize { get; set; } = 100;
}
