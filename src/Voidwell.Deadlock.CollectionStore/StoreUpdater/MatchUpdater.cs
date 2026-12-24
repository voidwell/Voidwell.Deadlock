using Microsoft.Extensions.Logging;
using Microsoft.Extensions.Options;
using Voidwell.Common.State;
using Voidwell.Deadlock.Collections.Collection;
using Voidwell.Deadlock.Data.Models;
using Voidwell.Deadlock.Data.Repositories.Abstractions;
using Voidwell.Deadlock.Data.Repositories.Models;

namespace Voidwell.Deadlock.CollectionStore.StoreUpdater;

/// <summary>
/// Keeps the match tables current. Matches reach the API long after they are played (a median of about six hours, and
/// a third take more than a day), so they can't be found by start time alone. Each run reads the matches the API fetched
/// in the last 10 minutes, whenever they were played, and stores the missing ones. A sweep over the matches that started
/// in the last days is the backstop: it runs on its own interval, and whenever a gap between runs could have hidden matches.
/// </summary>
public class MatchUpdater : StatefulHostedService
{
    public const string SchedulerId = "MatchUpdater";
    public const string SweepSchedulerId = "MatchUpdaterSweep";

    /// <summary>
    /// How far back /v1/matches/recently-fetched reaches. A gap between successful runs longer than this needs a sweep.
    /// </summary>
    public static readonly TimeSpan RecentlyFetchedWindow = TimeSpan.FromMinutes(10);

    private readonly IMatchCollection _matchCollection;
    private readonly IMatchRepository _matchRepository;
    private readonly IUpdaterSchedulerRepository _updaterSchedulerRepository;
    private readonly MatchUpdaterOptions _options;
    private readonly ILogger<MatchUpdater> _logger;

    private readonly SemaphoreSlim _runLock = new(1, 1);
    private readonly object _timerLock = new();
    private Timer? _timer;
    private CancellationTokenSource? _stopping;

    private DateTime? _lastRunUtc;
    private DateTime? _lastSweepUtc;
    private int _lastMatchesAdded;
    private int _lastSweepMatchesAdded;
    private string? _lastError;

    public MatchUpdater(IMatchCollection matchCollection, IMatchRepository matchRepository,
        IUpdaterSchedulerRepository updaterSchedulerRepository, IOptions<MatchUpdaterOptions> options, ILogger<MatchUpdater> logger)
    {
        _matchCollection = matchCollection;
        _matchRepository = matchRepository;
        _updaterSchedulerRepository = updaterSchedulerRepository;
        _options = options.Value;
        _logger = logger;
    }

    public override async Task OnApplicationStartup(CancellationToken cancellationToken)
    {
        _lastRunUtc = (await _updaterSchedulerRepository.GetUpdaterHistoryByServiceNameAsync(SchedulerId))?.LastUpdateDate;
        _lastSweepUtc = (await _updaterSchedulerRepository.GetUpdaterHistoryByServiceNameAsync(SweepSchedulerId))?.LastUpdateDate;
    }

    public override Task StartAsync(CancellationToken cancellationToken)
    {
        StartTimer();
        return Task.CompletedTask;
    }

    public override Task StopAsync(CancellationToken cancellationToken)
    {
        StopTimer();
        return Task.CompletedTask;
    }

    public override Task<object?> GetStatusAsync(CancellationToken cancellationToken)
    {
        return Task.FromResult<object?>(new
        {
            LastSuccessfulRunUtc = _lastRunUtc,
            LastMatchesAdded = _lastMatchesAdded,
            LastSweepUtc = _lastSweepUtc,
            LastSweepMatchesAdded = _lastSweepMatchesAdded,
            LastError = _lastError
        });
    }

    /// <summary>
    /// Whether a run starting at <paramref name="now"/> should also sweep: when no sweep has finished within the sweep
    /// interval, or when the last successful run is too long ago for the recently fetched list to cover the gap.
    /// </summary>
    public static bool IsSweepDue(DateTime now, DateTime? lastRunUtc, DateTime? lastSweepUtc, TimeSpan sweepInterval)
    {
        if (lastSweepUtc == null || now - lastSweepUtc.Value >= sweepInterval)
        {
            return true;
        }

        return lastRunUtc == null || now - lastRunUtc.Value > RecentlyFetchedWindow;
    }

    /// <summary>
    /// Runs one update. Returns the number of matches added, or null if a run was already in progress.
    /// </summary>
    public async Task<int?> RunOnceAsync(CancellationToken cancellationToken)
    {
        if (!await _runLock.WaitAsync(0, cancellationToken))
        {
            return null;
        }

        try
        {
            var runStart = DateTime.UtcNow;
            var sweepInterval = TimeSpan.FromHours(Math.Max(1, _options.MatchUpdateSweepIntervalHours));
            var sweep = IsSweepDue(runStart, _lastRunUtc, _lastSweepUtc, sweepInterval);

            var added = await StoreRecentlyFetchedAsync(cancellationToken);

            // Recorded before the sweep: the recently fetched list covered the time up to this run, and a sweep can take a
            // while. A failed sweep is retried on the next run because its own time only moves when it completes.
            await _updaterSchedulerRepository.UpsertAsync(new UpdaterScheduler { Id = SchedulerId, LastUpdateDate = runStart });
            _lastRunUtc = runStart;
            _lastMatchesAdded = added;

            if (sweep)
            {
                _lastSweepMatchesAdded = await SweepAsync(runStart, cancellationToken);
                added += _lastSweepMatchesAdded;

                await _updaterSchedulerRepository.UpsertAsync(new UpdaterScheduler { Id = SweepSchedulerId, LastUpdateDate = runStart });
                _lastSweepUtc = runStart;

                // Read the recently fetched list again, so the time the sweep took doesn't look like a gap to the next run,
                // which would sweep again.
                var afterSweep = DateTime.UtcNow;
                var addedAfterSweep = await StoreRecentlyFetchedAsync(cancellationToken);
                added += addedAfterSweep;
                _lastMatchesAdded += addedAfterSweep;

                await _updaterSchedulerRepository.UpsertAsync(new UpdaterScheduler { Id = SchedulerId, LastUpdateDate = afterSweep });
                _lastRunUtc = afterSweep;
            }

            _lastError = null;
            return added;
        }
        catch (Exception ex) when (ex is not OperationCanceledException)
        {
            _lastError = ex.Message;
            _logger.LogError(ex, "Match update failed.");
            throw;
        }
        finally
        {
            _runLock.Release();
        }
    }

    private async Task<int> StoreRecentlyFetchedAsync(CancellationToken cancellationToken)
    {
        var recent = (await _matchCollection.ListRecentlyFetchedAsync(cancellationToken))
            .Where(a => a.IsStored)
            .DistinctBy(a => a.MatchId)
            .ToList();

        if (recent.Count == 0)
        {
            return 0;
        }

        var earliestStart = DateTimeOffset.FromUnixTimeSeconds(recent.Min(a => a.StartTime)).UtcDateTime;
        var added = await StoreMissingAsync(recent.Select(a => a.MatchId).ToList(), earliestStart, cancellationToken);

        _logger.LogInformation("Match update: {Recent} matches fetched recently, {Added} added.", recent.Count, added);
        return added;
    }

    private async Task<int> SweepAsync(DateTime runStart, CancellationToken cancellationToken)
    {
        var since = runStart.AddDays(-Math.Max(1, _options.MatchUpdateSweepDays));
        var listed = 0;
        var added = 0;

        _logger.LogInformation("Match sweep: checking matches that started since {Since:u}.", since);

        // Page by page, so a sweep over days of matches never holds them all in memory.
        await foreach (var page in _matchCollection.ListMatchPagesAsync(since, cancellationToken))
        {
            listed += page.Count;
            added += await StoreMissingAsync(page.Select(a => a.MatchId).Distinct().ToList(), since, cancellationToken);
        }

        _logger.LogInformation("Match sweep complete: {Listed} matches listed, {Added} added.", listed, added);
        return added;
    }

    private async Task<int> StoreMissingAsync(IReadOnlyCollection<long> matchIds, DateTime earliestStart, CancellationToken cancellationToken)
    {
        var existing = await _matchRepository.GetExistingMatchIdsAsync(matchIds, earliestStart, cancellationToken);
        var missing = matchIds.Where(a => !existing.Contains(a)).ToList();

        var added = 0;
        foreach (var batch in missing.Chunk(Math.Max(1, _options.MatchUpdateBatchSize)))
        {
            added += await FetchAndStoreAsync(batch, cancellationToken);
        }

        return added;
    }

    private async Task<int> FetchAndStoreAsync(IReadOnlyCollection<long> matchIds, CancellationToken cancellationToken)
    {
        var records = new List<MatchRecord>(matchIds.Count);

        // The API can return a match twice; storing it twice would fail the whole batch on its primary key.
        await foreach (var match in _matchCollection.GetMatchesAsync(matchIds, cancellationToken))
        {
            records.Add(MatchMapper.Map(match));
        }

        records = records.DistinctBy(a => a.Match.MatchId).ToList();
        await _matchRepository.InsertAsync(records, cancellationToken);

        return records.Count;
    }

    private void StartTimer()
    {
        lock (_timerLock)
        {
            if (_timer != null)
            {
                return;
            }

            _stopping = new CancellationTokenSource();
            var interval = TimeSpan.FromMinutes(Math.Max(1, _options.MatchUpdateIntervalMinutes));
            _timer = new Timer(HandleTimerAsync, null, TimeSpan.Zero, interval);
        }
    }

    private void StopTimer()
    {
        lock (_timerLock)
        {
            _timer?.Dispose();
            _timer = null;

            _stopping?.Cancel();
            _stopping?.Dispose();
            _stopping = null;
        }
    }

    private async void HandleTimerAsync(object? state)
    {
        var stopping = _stopping;
        if (stopping == null)
        {
            return;
        }

        try
        {
            await RunOnceAsync(stopping.Token);
        }
        catch (Exception)
        {
            // Already logged and recorded by RunOnceAsync. The next tick retries.
        }
    }
}
