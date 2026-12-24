using Microsoft.Extensions.Logging;
using Microsoft.Extensions.Options;
using Voidwell.Deadlock.Data.Repositories.Abstractions;

namespace Voidwell.Deadlock.Analytics;

public interface IRollupService
{
    /// <summary>
    /// Recomputes the newest days whose matches changed since they were rolled up. Returns how many days were rebuilt.
    /// </summary>
    Task<int> UpdateRecentAsync(CancellationToken cancellationToken);

    /// <summary>
    /// Recomputes every day in the range, oldest first, reporting each finished day to <paramref name="onDayCompleted"/>.
    /// </summary>
    Task RebuildAsync(DateOnly from, DateOnly to, Action<DateOnly>? onDayCompleted, CancellationToken cancellationToken);
}

public class RollupService : IRollupService
{
    private readonly IRollupRepository _rollupRepository;
    private readonly RollupOptions _options;
    private readonly ILogger<RollupService> _logger;

    public RollupService(IRollupRepository rollupRepository, IOptions<RollupOptions> options, ILogger<RollupService> logger)
    {
        _rollupRepository = rollupRepository;
        _options = options.Value;
        _logger = logger;
    }

    public async Task<int> UpdateRecentAsync(CancellationToken cancellationToken)
    {
        var matchDays = await _rollupRepository.GetMatchDayRangeAsync(cancellationToken);
        if (matchDays == null)
        {
            return 0;
        }

        // Only the newest days are checked. Building older history is a deliberate step (a rebuild), because it should
        // wait until the history has finished loading.
        var to = matchDays.Value.Last;
        var from = to.AddDays(-(Math.Max(1, _options.RollupLookbackDays) - 1));

        var matchCounts = await _rollupRepository.GetMatchCountsByDayAsync(from, cancellationToken);
        var rolledUpCounts = await _rollupRepository.GetRolledUpMatchCountsByDayAsync(from, cancellationToken);
        var days = SelectDaysToRebuild(matchCounts, rolledUpCounts, from, to, _options.RollupMinChangePercent);

        foreach (var day in days)
        {
            await RebuildAsync(day, day, null, cancellationToken);
        }

        return days.Count;
    }

    /// <summary>
    /// The days from <paramref name="from"/> to <paramref name="to"/> whose rollups are missing or out of date: days with
    /// matches but no rollups, and days whose match count differs from their rollups' by more than
    /// <paramref name="minChangePercent"/>.
    /// </summary>
    public static IReadOnlyList<DateOnly> SelectDaysToRebuild(IReadOnlyDictionary<DateOnly, long> matchCounts,
        IReadOnlyDictionary<DateOnly, long> rolledUpCounts, DateOnly from, DateOnly to, double minChangePercent)
    {
        var days = new List<DateOnly>();

        for (var day = from; day <= to; day = day.AddDays(1))
        {
            var matches = matchCounts.GetValueOrDefault(day);
            if (matches == 0)
            {
                continue;
            }

            if (!rolledUpCounts.TryGetValue(day, out var rolledUp) || Math.Abs(matches - rolledUp) > rolledUp * minChangePercent / 100)
            {
                days.Add(day);
            }
        }

        return days;
    }

    public async Task RebuildAsync(DateOnly from, DateOnly to, Action<DateOnly>? onDayCompleted, CancellationToken cancellationToken)
    {
        for (var day = from; day <= to; day = day.AddDays(1))
        {
            cancellationToken.ThrowIfCancellationRequested();

            await _rollupRepository.RebuildDayAsync(day, cancellationToken);
            onDayCompleted?.Invoke(day);

            _logger.LogInformation("Rolled up {Day:yyyy-MM-dd}.", day);
        }
    }
}
