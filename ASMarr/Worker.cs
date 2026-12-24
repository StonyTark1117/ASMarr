using Microsoft.AspNetCore.SignalR;
using System.Text.Json;

namespace ASMarr;
public sealed class StatusHub(SessionSecurity sessions):Hub
{
    public override Task OnConnectedAsync(){sessions.Track(Context);return base.OnConnectedAsync();}
    public override Task OnDisconnectedAsync(Exception? exception){sessions.Untrack(Context.ConnectionId);return base.OnDisconnectedAsync(exception);}
}

public sealed class Worker(Store store,ProviderProcess providers,IHubContext<StatusHub> hub,INotificationProvider notifications,ILogger<Worker> logger):BackgroundService
{
    readonly string owner=Guid.NewGuid().ToString("N");
    protected override async Task ExecuteAsync(CancellationToken stoppingToken)
    {
        // Root-owned upgrade drop-in only. Do not even recover interrupted
        // work while an operator verifies a replacement against frozen state.
        if(Environment.GetEnvironmentVariable("ASMARR_MAINTENANCE_HOLD")=="1")
        {
            while(!stoppingToken.IsCancellationRequested)await Task.Delay(TimeSpan.FromSeconds(2),stoppingToken);
            return;
        }
        // A terminated process cannot resume an executing command. Backfill
        // checkpoints are safe to requeue; other interrupted mutations remain
        // available for explicit review.
        store.RecoverOrphanedWork();
        var nextBackfillRecovery=DateTimeOffset.MinValue;
        if(store.Setting("installation.kind")!="fresh"&&store.Setting("recovery.hold")!="true"&&store.Query("SELECT key FROM assets LIMIT 1").Count==0&&File.Exists(System.IO.Path.Combine(store.ConfigRoot,"sources.yaml"))&&store.Query("SELECT id FROM commands WHERE name='migration' AND state='queued'").Count==0)
            store.Enqueue("migration",new {});
        while(!stoppingToken.IsCancellationRequested)
        {
            try
            {
                // An offline restore is inert even with resumable backfills.
                if(store.Setting("recovery.hold")=="true")
                {await Task.Delay(TimeSpan.FromSeconds(2),stoppingToken);continue;}
                // No command is executing while this loop is running. Repair
                // any command left `running` by a failed cleanup write so its
                // scheduled task can run again without a service restart.
                if(store.Query("SELECT id FROM commands WHERE state='running' LIMIT 1").Count>0||
                   store.Query("SELECT recording_key FROM media_assets WHERE media_kind='Video' AND state='downloading' AND saved_path IS NULL AND acquired IS NULL LIMIT 1").Count>0||
                   store.Query("SELECT id FROM backfill_jobs WHERE media_kind='Video' AND state='running' LIMIT 1").Count>0)
                    store.RecoverOrphanedWork();
                var now=DateTimeOffset.UtcNow.ToString("O");
                if(DateTimeOffset.UtcNow>=nextBackfillRecovery)
                {
                    store.EnqueueResumableVideoBackfills(TimeSpan.FromMinutes(5));
                    nextBackfillRecovery=DateTimeOffset.UtcNow.AddMinutes(1);
                }
                foreach(var t in store.Query("SELECT * FROM tasks WHERE enabled=1 AND next_run<=$now",("now",now)))
                {
                    string name=t["name"]!.ToString()!;
                    if(store.Query("SELECT id FROM commands WHERE name=$name AND state IN ('queued','running')",("name",name)).Count==0)
                        store.Enqueue(name,new {trigger="scheduler",scheduledTask=name,scheduledFor=t["next_run"]});
                    store.Execute("UPDATE tasks SET next_run=$next WHERE name=$name",("name",name),("next",DateTimeOffset.UtcNow.AddSeconds(Convert.ToInt32(t["interval_seconds"])).ToString("O")));
                }
                // Keep acquisition flowing while long creator history scans
                // are queued; otherwise a daily batch of full-history jobs can
                // sit ahead of video-queue for hours in FIFO order.
                var command=store.NextQueuedCommand();
                if(command!=null) await ExecuteCommand(command,stoppingToken);
            }
            catch(OperationCanceledException) when(stoppingToken.IsCancellationRequested) { break; }
            catch(Exception e)
            {
                logger.LogError(e,"Worker loop failed");
                // A busy database can cause the original failure and reject
                // this diagnostic insert too. The journal already has the
                // exception; keep the worker alive to retry on the next loop.
                try { store.Log("error","Worker loop failed: "+e.GetType().Name); }
                catch(Exception logError) { logger.LogWarning(logError,"Could not persist worker error log"); }
            }
            await Task.Delay(TimeSpan.FromSeconds(2),stoppingToken);
        }
    }
    async Task ExecuteCommand(Dictionary<string,object?> c,CancellationToken ct)
    {
        string id=c["id"]!.ToString()!,name=c["name"]!.ToString()!;
        // All provider work shares a renewable database lease. Different task
        // names cannot race discovery, transfer publication or Plex mutations.
        var now=DateTimeOffset.UtcNow;
        if(!store.TryAcquireLease("providers",owner,TimeSpan.FromMinutes(2)))return;
        using var leaseCancel=CancellationTokenSource.CreateLinkedTokenSource(ct);
        var lease=Task.Run(async()=>
        {
            try
            {
                while(!leaseCancel.IsCancellationRequested)
                {
                    await Task.Delay(30000,leaseCancel.Token);
                    if(!store.RenewLease("providers",owner,TimeSpan.FromMinutes(2)))
                    {leaseCancel.Cancel();return;}
                }
            }
            catch(OperationCanceledException) when(leaseCancel.IsCancellationRequested) { }
            catch(Exception e)
            {
                logger.LogWarning(e,"Provider lease renewal failed; cancelling command");
                leaseCancel.Cancel();
            }
        },leaseCancel.Token);
        if(store.Execute("UPDATE commands SET state='running',started=$now WHERE id=$id AND state='queued'",("id",id),("now",now.ToString("O")))!=1)
        {
            store.ReleaseLease("providers",owner);leaseCancel.Cancel();try{await lease;}catch(OperationCanceledException){}return;
        }
        await hub.Clients.All.SendAsync("status",new {id,name,state="running"},ct);
        try
        {
            using var timeout=CancellationTokenSource.CreateLinkedTokenSource(leaseCancel.Token);timeout.CancelAfter(TimeSpan.FromMinutes(30));
            using var args=JsonDocument.Parse(c["arguments"]!.ToString()!);
            bool shadow=store.Setting("mode","shadow")!="production";
            if(name=="discovery"&&store.Query("SELECT id FROM migration_audits LIMIT 1").Count==0)throw new InvalidOperationException("Complete the migration audit before discovery");
            object result=name switch
            {
                "migration" => await providers.Run("migrate",new {},timeout.Token),
                "discovery" => await providers.Run("discover",new {shadow,kind=args.RootElement.TryGetProperty("kind",out var k)?k.GetString():"all"},timeout.Token),
                "source-suggest" => await providers.Run("source-suggest",args.RootElement,timeout.Token),
                "source-preview" => await providers.Run("source-preview",args.RootElement,timeout.Token),
                "eligibility-repair-preview" => await providers.Run("eligibility-repair-preview",args.RootElement,timeout.Token),
                "eligibility-repair-apply" => await providers.Run("eligibility-repair-apply",args.RootElement,timeout.Token),
                "audio-backfill" => await providers.Run("audio-backfill",args.RootElement,timeout.Token),
                "video-backfill" => await RunVideoBackfill(args.RootElement,id,timeout.Token),
                "disk-scan" => await providers.Run("scan",new {},timeout.Token),
                "plex-verify" => await providers.Run("plex-verify",new {},timeout.Token),
                "playlists-verify" => await providers.Run("playlists-verify",new {},timeout.Token),
                "plex" => shadow ? new {status="shadow",message="Plex writes disabled"} : (object)await providers.Run("plex",new {},timeout.Token),
                "plex-video-verify" => await providers.Run("plex-video-verify",new {},timeout.Token),
                "plex-video-metadata-verify" => await providers.Run("plex-video-metadata-verify",new {},timeout.Token),
                "plex-video" => shadow ? new {status="shadow",message="Plex video writes disabled"} : (object)await providers.Run("plex-video",new {},timeout.Token),
                "playlists" => await providers.Run("playlists",new {preview=shadow},timeout.Token),
                "queue" => shadow ? new {status="shadow",message="Acquisitions disabled"} : (object)await providers.Run("process-queue",new {},timeout.Token),
                "video-queue" => shadow ? new {status="shadow",message="Video acquisitions disabled"} : (object)await providers.Run("video-process-queue",new {},timeout.Token),
                "health" => new {status="ok",integrity=store.Query("PRAGMA quick_check"),mode=store.Setting("mode")},
                "backup" => await providers.Run("backup",new {},timeout.Token),
                "source-test" => await providers.Run("test-source",args.RootElement,timeout.Token),
                "search" => await providers.Run("search",args.RootElement,timeout.Token),
                "grab" => await providers.Run("grab",args.RootElement,timeout.Token),
                "manual-import" => await providers.Run("manual-import",args.RootElement,timeout.Token),
                "creator-remove" => await providers.Run("creator-remove",args.RootElement,timeout.Token),
                "rename-preview" => await providers.Run("rename-preview",args.RootElement,timeout.Token),
                "integration-test" => await providers.Run("integration-test",args.RootElement,timeout.Token),
                _ => throw new InvalidOperationException("Unsupported command")
            };
            string json=JsonSerializer.Serialize(result);
            store.Execute("UPDATE commands SET state='completed',result=$result,finished=$now WHERE id=$id",("id",id),("result",json),("now",DateTimeOffset.UtcNow.ToString("O")));
            store.Execute("UPDATE tasks SET last_run=$now,last_result=$result WHERE name=$name",("name",name),("now",DateTimeOffset.UtcNow.ToString("O")),("result",json));
            var acquisitionStatus = result is JsonElement resultElement && resultElement.TryGetProperty("status",out var statusElement)
                ? statusElement.GetString() : null;
            store.Log(acquisitionStatus is "failed" or "degraded" or "paused_source" ? "warning" : "info",
                      name + " " + (acquisitionStatus ?? "completed"));
            if(name=="discovery"&&!shadow)store.EnqueueMonitoredVideoBackfills();
            if(name is "video-backfill" or "video-queue")await hub.Clients.All.SendAsync("assetState",new {mediaKind="Video",command=id,state="updated"},ct);
            if(name=="disk-scan"&&result is JsonElement scanResult&&scanResult.TryGetProperty("video",out var videoScan)&&videoScan.TryGetProperty("changes",out var fileChanges))
                foreach(var change in fileChanges.EnumerateArray())
                    await hub.Clients.All.SendAsync("assetState",new {mediaKind="Video",command=id,
                        recordingKey=change.GetProperty("key").GetString(),
                        state=change.GetProperty("status").GetString()},ct);
            if(name=="video-queue"&&result is JsonElement videoResult&&videoResult.TryGetProperty("jobs",out var videoJobs))
                foreach(var job in videoJobs.EnumerateArray())
                    await hub.Clients.All.SendAsync("assetState",new {mediaKind="Video",command=id,
                        recordingKey=job.TryGetProperty("key",out var videoKey)?videoKey.GetString():null,
                        state=job.TryGetProperty("status",out var videoState)?videoState.GetString():"updated"},ct);
            if(name=="queue"&&result is JsonElement mediaQueueResult&&mediaQueueResult.TryGetProperty("downloads",out var downloads)&&
               downloads.TryGetProperty("jobs",out var downloadJobs))
                foreach(var job in downloadJobs.EnumerateArray())
                    if(job.TryGetProperty("mediaKind",out var mediaKind))
                        await hub.Clients.All.SendAsync("assetState",new {mediaKind=mediaKind.GetString(),command=id,
                            recordingKey=job.TryGetProperty("key",out var downloadKey)?downloadKey.GetString():null,
                            state=job.TryGetProperty("status",out var downloadState)?downloadState.GetString():"updated"},ct);
            if(name=="grab"&&result is JsonElement grabResult&&grabResult.TryGetProperty("mediaKind",out var grabbedKind))
                await hub.Clients.All.SendAsync("assetState",new {mediaKind=grabbedKind.GetString(),command=id,
                    recordingKey=grabResult.TryGetProperty("key",out var grabbedKey)?grabbedKey.GetString():null,
                    state=grabResult.TryGetProperty("status",out var grabbedState)?grabbedState.GetString():"updated"},ct);
            if(name=="queue"&&!shadow&&result is JsonElement queueResult&&queueResult.TryGetProperty("saved",out var saved)&&saved.GetArrayLength()>0)
            {
                try{await notifications.Notify($"ASMarr imported {saved.GetArrayLength()} recordings.",ct);}catch(Exception){store.Log("warning","Import succeeded; notification delivery failed");}
            }
        }
        catch(Exception e)
        {
            store.Execute("UPDATE commands SET state='failed',error=$error,finished=$now WHERE id=$id",("id",id),("error",e.Message),("now",DateTimeOffset.UtcNow.ToString("O")));
            store.Log("error",name+": "+e.Message); logger.LogWarning("Command {Name} failed: {Type}",name,e.GetType().Name);
            if(name is "queue" or "discovery")try{await notifications.Notify($"ASMarr {name} failed. Check System tasks for details.",ct);}catch(Exception){store.Log("warning","Failure notification delivery failed");}
        }
        finally
        {
            leaseCancel.Cancel();try{await lease;}catch(OperationCanceledException){}
            store.ReleaseLease("providers",owner);
            await hub.Clients.All.SendAsync("status",new {id,name,state="finished"},ct);
        }
    }
    async Task<JsonElement> RunVideoBackfill(JsonElement arguments,string commandId,CancellationToken ct)
    {
        int creatorId=arguments.GetProperty("creatorId").GetInt32();
        Dictionary<string,string?> observed=store.Query("SELECT m.recording_key,m.state FROM media_assets m JOIN assets a ON a.key=m.recording_key WHERE m.media_kind='Video' AND a.creator=(SELECT name FROM creators WHERE id=$creator)",("creator",creatorId))
            .ToDictionary(row=>row["recording_key"]!.ToString()!,row=>row["state"]?.ToString());
        async Task PublishAssetChanges()
        {
            foreach(var row in store.Query("SELECT m.recording_key,m.state FROM media_assets m JOIN assets a ON a.key=m.recording_key WHERE m.media_kind='Video' AND a.creator=(SELECT name FROM creators WHERE id=$creator)",("creator",creatorId)))
            {
                string key=row["recording_key"]!.ToString()!,state=row["state"]?.ToString()??"updated";
                if(!observed.TryGetValue(key,out var previous)||previous!=state)
                {
                    observed[key]=state;
                    await hub.Clients.All.SendAsync("assetState",new {mediaKind="Video",command=commandId,recordingKey=key,state},ct);
                }
            }
        }
        var run=providers.Run("video-backfill",arguments,ct);string? previous=null;
        while(!run.IsCompleted)
        {
            var job=store.Query("SELECT * FROM backfill_jobs WHERE creator_id=$creator AND media_kind='Video' ORDER BY started DESC LIMIT 1",("creator",creatorId)).FirstOrDefault();
            if(job!=null)
            {
                string current=JsonSerializer.Serialize(job);
                if(current!=previous)
                {
                    previous=current;
                    await hub.Clients.All.SendAsync("backfillProgress",new {mediaKind="Video",command=commandId,creatorId,job},ct);
                }
            }
            await PublishAssetChanges();
            await Task.WhenAny(run,Task.Delay(500,ct));
        }
        var result=await run;
        await PublishAssetChanges();
        await hub.Clients.All.SendAsync("backfillProgress",new {mediaKind="Video",command=commandId,creatorId,result},ct);
        return result;
    }
}
