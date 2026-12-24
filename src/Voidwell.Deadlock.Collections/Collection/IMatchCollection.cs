using Voidwell.Deadlock.Collections.Models;

namespace Voidwell.Deadlock.Collections.Collection;

/// <summary>
/// Normal-mode ranked and unranked matches. Unlike the reference-data collections this one is not synced as a whole:
/// it lists matches cheaply, then fetches full metadata for chosen matches.
/// </summary>
public interface IMatchCollection
{
    /// <summary>
    /// The matches the API fetched in the last 10 minutes, whenever they were played. Matches often reach the API hours or
    /// days after they start, so this is how late matches are found.
    /// </summary>
    Task<IReadOnlyList<RecentlyFetchedMatchModel>> ListRecentlyFetchedAsync(CancellationToken cancellationToken = default);

    /// <summary>
    /// Lists every match that started at or after <paramref name="since"/>, with match info only (no players), one page at
    /// a time in match id order.
    /// </summary>
    IAsyncEnumerable<IReadOnlyList<MatchMetadataModel>> ListMatchPagesAsync(DateTime since, CancellationToken cancellationToken = default);

    /// <summary>
    /// Fetches full metadata, including players, items and stats, for the given matches.
    /// </summary>
    IAsyncEnumerable<MatchMetadataModel> GetMatchesAsync(IReadOnlyCollection<long> matchIds, CancellationToken cancellationToken = default);
}
