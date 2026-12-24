namespace Voidwell.Deadlock.Collections.Models;

/// <summary>
/// One match from /v1/matches/recently-fetched. Unlike /v1/matches/metadata, this endpoint returns the modes as the game's
/// numeric codes and the start time as Unix seconds.
/// </summary>
public class RecentlyFetchedMatchModel
{
    public const int NormalGameMode = 1;
    public const int UnrankedMatchMode = 1;
    public const int RankedMatchMode = 4;

    public long MatchId { get; set; }
    public long StartTime { get; set; }
    public int MatchMode { get; set; }
    public int GameMode { get; set; }

    /// <summary>
    /// Whether the match is one the app stores: Normal mode, ranked or unranked.
    /// </summary>
    public bool IsStored => GameMode == NormalGameMode && MatchMode is UnrankedMatchMode or RankedMatchMode;
}
