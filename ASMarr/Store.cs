using Microsoft.Data.Sqlite;
using System.Text.Json;

namespace ASMarr;

public sealed class Store
{
    readonly object logLock=new();
    public string Root { get; } = Environment.GetEnvironmentVariable("ASMARR_STATE") ?? "/var/lib/asmarr";
    public string ConfigRoot { get; } = Environment.GetEnvironmentVariable("ASMARR_CONFIG") ?? "/etc/asmarr";
    public string Path => System.IO.Path.Combine(Root, "asmarr.db");
    public SqliteConnection Open()
    {
        var db = new SqliteConnection(new SqliteConnectionStringBuilder { DataSource = Path, DefaultTimeout = 30 }.ToString());
        db.Open();
        using var c = db.CreateCommand(); c.CommandText = "PRAGMA foreign_keys=ON; PRAGMA busy_timeout=30000;"; c.ExecuteNonQuery();
        return db;
    }
    public void Initialize()
    {
        Directory.CreateDirectory(Root); Directory.CreateDirectory(ConfigRoot);
        Directory.CreateDirectory(System.IO.Path.Combine(Root, "backups"));
        Directory.CreateDirectory(System.IO.Path.Combine(Root, "logs"));
        using var db = Open(); using var c = db.CreateCommand();
        c.CommandText = """
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY, applied TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS downloads(id TEXT PRIMARY KEY,source TEXT,url TEXT,creator TEXT,title TEXT,saved_path TEXT,ts INTEGER);
        CREATE TABLE IF NOT EXISTS assets(key TEXT PRIMARY KEY,url TEXT,targets TEXT,source TEXT,creator TEXT,title TEXT,published INTEGER,saved_path TEXT,state TEXT,attempts INTEGER DEFAULT 0,retry_after INTEGER DEFAULT 0,error TEXT,acquired INTEGER);
        CREATE TABLE IF NOT EXISTS aliases(id TEXT PRIMARY KEY,asset_key TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT);
        CREATE TABLE IF NOT EXISTS sources(name TEXT PRIMARY KEY,status TEXT,last_attempt INTEGER,last_success INTEGER,last_download INTEGER,details TEXT);
        CREATE TABLE IF NOT EXISTS runs(started INTEGER PRIMARY KEY,finished INTEGER,status TEXT,details TEXT);
        CREATE TABLE IF NOT EXISTS creators(id INTEGER PRIMARY KEY,name TEXT UNIQUE NOT NULL,aliases TEXT NOT NULL DEFAULT '[]',path TEXT NOT NULL,tags TEXT NOT NULL DEFAULT '[]',monitored INTEGER NOT NULL DEFAULT 1,profile_id INTEGER NOT NULL DEFAULT 1,monitor_video INTEGER NOT NULL DEFAULT 0,video_quality_profile_id INTEGER NOT NULL DEFAULT 1,follow_mode TEXT NOT NULL DEFAULT 'explicit',follow_mode_review INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS identities(id INTEGER PRIMARY KEY,creator_id INTEGER REFERENCES creators(id),kind TEXT NOT NULL,handle TEXT NOT NULL,enabled INTEGER NOT NULL DEFAULT 1,UNIQUE(creator_id,kind,handle));
        CREATE TABLE IF NOT EXISTS profiles(id INTEGER PRIMARY KEY,name TEXT NOT NULL,settings TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS video_quality_profiles(id INTEGER PRIMARY KEY,name TEXT UNIQUE NOT NULL,resolution TEXT NOT NULL,settings TEXT NOT NULL,is_builtin INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS media_assets(recording_key TEXT NOT NULL REFERENCES assets(key) ON DELETE CASCADE,media_kind TEXT NOT NULL CHECK(media_kind IN ('Audio','Video')),wanted INTEGER NOT NULL DEFAULT 1,state TEXT NOT NULL DEFAULT 'wanted',saved_path TEXT,source_url TEXT,provider_id TEXT,attempts INTEGER NOT NULL DEFAULT 0,retry_after INTEGER NOT NULL DEFAULT 0,error TEXT,acquired INTEGER,details TEXT NOT NULL DEFAULT '{}',PRIMARY KEY(recording_key,media_kind));
        CREATE TABLE IF NOT EXISTS video_candidates(id INTEGER PRIMARY KEY,recording_key TEXT NOT NULL REFERENCES assets(key) ON DELETE CASCADE,provider TEXT NOT NULL,provider_id TEXT,url TEXT NOT NULL,normalized_url TEXT NOT NULL,fingerprint TEXT,resolution INTEGER,source_quality INTEGER NOT NULL DEFAULT 0,bitrate INTEGER NOT NULL DEFAULT 0,video_codec TEXT,audio_codec TEXT,container TEXT,requires_transcode INTEGER NOT NULL DEFAULT 0,interactive_only INTEGER NOT NULL DEFAULT 0,details TEXT NOT NULL DEFAULT '{}',UNIQUE(provider,provider_id),UNIQUE(normalized_url));
        CREATE TABLE IF NOT EXISTS backfill_jobs(id TEXT PRIMARY KEY,creator_id INTEGER NOT NULL REFERENCES creators(id),media_kind TEXT NOT NULL,state TEXT NOT NULL,discovered INTEGER NOT NULL DEFAULT 0,eligible INTEGER NOT NULL DEFAULT 0,total INTEGER NOT NULL DEFAULT 0,cursor TEXT,started TEXT NOT NULL,updated TEXT NOT NULL,finished TEXT,error TEXT);
        CREATE TRIGGER IF NOT EXISTS assets_media_audio_insert AFTER INSERT ON assets BEGIN
          INSERT OR IGNORE INTO media_assets(recording_key,media_kind,wanted,state,saved_path,attempts,retry_after,error,acquired)
          VALUES(NEW.key,'Audio',CASE WHEN NEW.state='suppressed' THEN 0 ELSE 1 END,CASE NEW.state WHEN 'pending' THEN 'wanted' ELSE NEW.state END,NEW.saved_path,NEW.attempts,NEW.retry_after,NEW.error,NEW.acquired);
        END;
        CREATE TRIGGER IF NOT EXISTS assets_media_audio_update AFTER UPDATE OF state,saved_path,attempts,retry_after,error,acquired ON assets BEGIN
          UPDATE media_assets SET wanted=CASE WHEN NEW.state='suppressed' THEN 0 ELSE wanted END,
            state=CASE NEW.state WHEN 'pending' THEN 'wanted' ELSE NEW.state END,saved_path=NEW.saved_path,
            attempts=NEW.attempts,retry_after=NEW.retry_after,error=NEW.error,acquired=NEW.acquired
          WHERE recording_key=NEW.key AND media_kind='Audio';
        END;
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS commands(id TEXT PRIMARY KEY,name TEXT NOT NULL,arguments TEXT NOT NULL,state TEXT NOT NULL,created TEXT NOT NULL,started TEXT,finished TEXT,result TEXT,error TEXT);
        CREATE TABLE IF NOT EXISTS tasks(name TEXT PRIMARY KEY,interval_seconds INTEGER NOT NULL,next_run TEXT NOT NULL,last_run TEXT,last_result TEXT,enabled INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE IF NOT EXISTS task_locks(name TEXT PRIMARY KEY,owner TEXT NOT NULL,expires TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS history(id INTEGER PRIMARY KEY,at TEXT NOT NULL,event TEXT NOT NULL,recording_key TEXT,details TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS queue(id TEXT PRIMARY KEY,recording_key TEXT NOT NULL,download_id TEXT UNIQUE,state TEXT NOT NULL,provider TEXT NOT NULL,details TEXT NOT NULL,created TEXT NOT NULL,media_kind TEXT NOT NULL DEFAULT 'Audio');
        CREATE TABLE IF NOT EXISTS blocklist(id INTEGER PRIMARY KEY,recording_key TEXT,download_id TEXT,reason TEXT NOT NULL,created TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS logs(id INTEGER PRIMARY KEY,at TEXT NOT NULL,level TEXT NOT NULL,message TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS shadow_cycles(id INTEGER PRIMARY KEY,started TEXT NOT NULL,finished TEXT,result TEXT NOT NULL,clean INTEGER NOT NULL DEFAULT 0,comparison TEXT NOT NULL DEFAULT '{}');
        CREATE TABLE IF NOT EXISTS migration_audits(id INTEGER PRIMARY KEY,at TEXT NOT NULL,result TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS creator_exclusions(name TEXT PRIMARY KEY COLLATE NOCASE,aliases TEXT NOT NULL DEFAULT '[]',identities TEXT NOT NULL DEFAULT '[]',removed INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS source_catalog(id TEXT PRIMARY KEY,identity_id INTEGER NOT NULL REFERENCES identities(id) ON DELETE CASCADE,provider_id TEXT NOT NULL,title TEXT NOT NULL,published INTEGER NOT NULL DEFAULT 0,duration REAL,eligible INTEGER NOT NULL DEFAULT 0,eligibility_reason TEXT NOT NULL,metadata TEXT NOT NULL DEFAULT '{}',recording_key TEXT REFERENCES assets(key),discovered TEXT NOT NULL,updated TEXT NOT NULL,UNIQUE(identity_id,provider_id));
        CREATE TABLE IF NOT EXISTS source_previews(id TEXT PRIMARY KEY,identity_id INTEGER REFERENCES identities(id) ON DELETE CASCADE,creator_id INTEGER NOT NULL REFERENCES creators(id) ON DELETE CASCADE,kind TEXT NOT NULL,identity TEXT NOT NULL,state TEXT NOT NULL,complete INTEGER NOT NULL DEFAULT 0,discovered INTEGER NOT NULL DEFAULT 0,eligible INTEGER NOT NULL DEFAULT 0,result TEXT NOT NULL DEFAULT '{}',created TEXT NOT NULL,expires TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS source_suggestions(id TEXT PRIMARY KEY,creator_id INTEGER NOT NULL REFERENCES creators(id) ON DELETE CASCADE,kind TEXT NOT NULL,identity TEXT NOT NULL,title TEXT,evidence TEXT NOT NULL DEFAULT '{}',score REAL NOT NULL DEFAULT 0,state TEXT NOT NULL DEFAULT 'pending',created TEXT NOT NULL,updated TEXT NOT NULL,UNIQUE(creator_id,kind,identity));
        CREATE INDEX IF NOT EXISTS assets_state ON assets(state,retry_after);
        CREATE INDEX IF NOT EXISTS assets_creator ON assets(creator);
        CREATE INDEX IF NOT EXISTS media_assets_state ON media_assets(media_kind,state,retry_after);
        CREATE INDEX IF NOT EXISTS video_candidates_recording ON video_candidates(recording_key);
        CREATE INDEX IF NOT EXISTS source_catalog_identity ON source_catalog(identity_id,published DESC);
        CREATE INDEX IF NOT EXISTS source_suggestions_creator ON source_suggestions(creator_id,state,score DESC);
        INSERT OR IGNORE INTO schema_migrations VALUES(1,strftime('%Y-%m-%dT%H:%M:%fZ','now'));
        """; c.ExecuteNonQuery();
        AddColumn(db,"creators","monitor_video","INTEGER NOT NULL DEFAULT 0");
        AddColumn(db,"creators","video_quality_profile_id","INTEGER NOT NULL DEFAULT 1");
        AddColumn(db,"queue","media_kind","TEXT NOT NULL DEFAULT 'Audio'");
        AddColumn(db,"creators","follow_mode","TEXT NOT NULL DEFAULT 'explicit'");
        AddColumn(db,"creators","follow_mode_review","INTEGER NOT NULL DEFAULT 0");
        AddColumn(db,"backfill_jobs","identity_id","INTEGER REFERENCES identities(id)");
        AddColumn(db,"backfill_jobs","preview_id","TEXT");
        AddColumn(db,"backfill_jobs","selected","INTEGER NOT NULL DEFAULT 0");
        AddColumn(db,"backfill_jobs","selection","TEXT NOT NULL DEFAULT '[]'");
        AddColumn(db,"backfill_jobs","downloaded","INTEGER NOT NULL DEFAULT 0");
        AddColumn(db,"backfill_jobs","imported","INTEGER NOT NULL DEFAULT 0");
        AddColumn(db,"backfill_jobs","plex_indexed","INTEGER NOT NULL DEFAULT 0");
        // Existing deployments become audio assets only. The video opt-in remains
        // false, so applying this migration can never initiate video work.
        using(var migrate=db.CreateCommand())
        {
            migrate.CommandText="""
            INSERT OR IGNORE INTO video_quality_profiles(id,name,resolution,settings,is_builtin) VALUES
              (1,'Any / highest preferred','Any','{"preferHighest":true}',1),
              (2,'2160p','2160p','{}',1),(3,'1440p','1440p','{}',1),
              (4,'1080p','1080p','{}',1),(5,'720p','720p','{}',1),(6,'480p','480p','{}',1);
            INSERT OR IGNORE INTO media_assets(recording_key,media_kind,wanted,state,saved_path,attempts,retry_after,error,acquired)
              SELECT key,'Audio',CASE WHEN state='suppressed' THEN 0 ELSE 1 END,
                CASE state WHEN 'pending' THEN 'wanted' ELSE state END,saved_path,attempts,retry_after,error,acquired FROM assets;
            INSERT OR IGNORE INTO schema_migrations VALUES(2,strftime('%Y-%m-%dT%H:%M:%fZ','now'));
            """;
            migrate.ExecuteNonQuery();
        }
        using(var publicSources=db.CreateCommand())
        {
            publicSources.CommandText="""
            UPDATE creators SET follow_mode_review=1
              WHERE NOT EXISTS(SELECT 1 FROM schema_migrations WHERE version=3);
            UPDATE creators SET follow_mode='discovered',follow_mode_review=0
              WHERE name IN (SELECT json_extract(json_each.value,'$.creator') FROM meta,json_each(meta.value)
                             WHERE meta.key='sfw_auto_creators' AND json_valid(meta.value));
            INSERT OR IGNORE INTO schema_migrations VALUES(3,strftime('%Y-%m-%dT%H:%M:%fZ','now'));
            """;
            publicSources.ExecuteNonQuery();
        }
        SettingDefault("mode", "shadow"); SettingDefault("naming", "{Creator}/Singles/{Title} [{SourceId}].{ext}");
        SettingDefault("root", "/mnt/cephfs/media/asmr");
        SettingDefault("video.root", "/mnt/cephfs/media/asmr-video");
        SettingDefault("video.free_space_gib", "20");
        SettingDefault("video.concurrency", "1");
        SettingDefault("video.naming", "{Creator}/{Year}/{Date} - {Title} [{Provider}-{SourceId}].{ext}");
        foreach (var (name, seconds) in new[] { ("discovery",86400), ("source-suggest",604800), ("queue",300), ("video-queue",300), ("disk-scan",86400), ("plex",600), ("plex-video",600), ("playlists",86400), ("health",300), ("backup",86400) })
            Execute("INSERT OR IGNORE INTO tasks(name,interval_seconds,next_run) VALUES($name,$seconds,$next)", ("name", name), ("seconds", seconds), ("next", DateTimeOffset.UtcNow.AddSeconds(name == "discovery" ? 60 : seconds).ToString("O")));
        InitializeFreshInstallation();
    }
    void InitializeFreshInstallation()
    {
        var marker=System.IO.Path.Combine(ConfigRoot,"fresh-install.json");
        if(!File.Exists(marker)||Setting("installation.kind")!="")return;
        using var input=JsonDocument.Parse(File.ReadAllText(marker));
        if(input.RootElement.GetProperty("kind").GetString()!="fresh")throw new InvalidOperationException("Invalid fresh-install marker");
        // This is new-instance initialization, never permission to bypass an
        // existing deployment's migration/cutover checks.
        if(Setting("mode")!="shadow"||Query("SELECT key FROM assets LIMIT 1").Count!=0||Query("SELECT id FROM creators LIMIT 1").Count!=0||Query("SELECT id FROM commands LIMIT 1").Count!=0||Query("SELECT id FROM migration_audits LIMIT 1").Count!=0)
            throw new InvalidOperationException("Fresh initialization requires an empty instance");
        string audio=input.RootElement.GetProperty("audioRoot").GetString()!,video=input.RootElement.GetProperty("videoRoot").GetString()!;
        if(!System.IO.Path.IsPathFullyQualified(audio)||!System.IO.Path.IsPathFullyQualified(video))throw new InvalidOperationException("Absolute roots required");
        using var db=Open();using var transaction=db.BeginTransaction();
        using var command=db.CreateCommand();command.Transaction=transaction;
        command.CommandText="""
            INSERT INTO settings(key,value) VALUES('installation.kind','fresh'),('recovery.hold','true') ON CONFLICT(key) DO UPDATE SET value=excluded.value;
            UPDATE settings SET value=$audio WHERE key='root';
            UPDATE settings SET value=$video WHERE key='video.root';
            UPDATE tasks SET enabled=0;
            INSERT INTO migration_audits(at,result) VALUES($now,'{"kind":"fresh","legacyImported":false,"note":"New empty instance; not a legacy migration acceptance"}');
            """;
        Bind(command,new[]{("audio",(object?)audio),("video",(object?)video),("now",(object?)DateTimeOffset.UtcNow.ToString("O"))});
        command.ExecuteNonQuery();transaction.Commit();
    }
    static void AddColumn(SqliteConnection db,string table,string column,string definition)
    {
        using var inspect=db.CreateCommand();inspect.CommandText=$"PRAGMA table_info({table})";
        using var reader=inspect.ExecuteReader();bool exists=false;
        while(reader.Read())if(string.Equals(reader.GetString(1),column,StringComparison.OrdinalIgnoreCase)){exists=true;break;}
        reader.Close();
        if(exists)return;
        using var alter=db.CreateCommand();alter.CommandText=$"ALTER TABLE {table} ADD COLUMN {column} {definition}";alter.ExecuteNonQuery();
    }
    public List<Dictionary<string,object?>> Query(string sql, params (string, object?)[] args)
    {
        using var db = Open(); using var c = db.CreateCommand(); c.CommandText = sql; Bind(c,args);
        using var r = c.ExecuteReader(); var rows = new List<Dictionary<string,object?>>();
        while (r.Read()) { var row = new Dictionary<string,object?>(); for (int i=0;i<r.FieldCount;i++) row[r.GetName(i)] = r.IsDBNull(i) ? null : r.GetValue(i); rows.Add(row); }
        return rows;
    }
    public int Execute(string sql, params (string, object?)[] args)
    { using var db = Open(); using var c = db.CreateCommand(); c.CommandText=sql; Bind(c,args); return c.ExecuteNonQuery(); }
    static void Bind(SqliteCommand c, (string,object?)[] args) { foreach (var (k,v) in args) c.Parameters.AddWithValue("$"+k,v??DBNull.Value); }
    public string Setting(string key, string fallback="") => Query("SELECT value FROM settings WHERE key=$key", ("key",key)).FirstOrDefault()?.GetValueOrDefault("value")?.ToString() ?? fallback;
    public void Set(string key,string value) => Execute("INSERT INTO settings VALUES($key,$value) ON CONFLICT(key) DO UPDATE SET value=excluded.value",("key",key),("value",value));
    void SettingDefault(string key,string value) => Execute("INSERT OR IGNORE INTO settings VALUES($key,$value)",("key",key),("value",value));
    public void Log(string level,string message)
    {
        Execute("INSERT INTO logs(at,level,message) VALUES($at,$level,$message)",("at",DateTimeOffset.UtcNow.ToString("O")),("level",level),("message",message));
        lock(logLock)File.AppendAllText(System.IO.Path.Combine(Root,"logs","asmarr.jsonl"),JsonSerializer.Serialize(new {at=DateTimeOffset.UtcNow,level,message})+"\n");
    }
    public string Enqueue(string name, object arguments)
    {
        string id=Guid.NewGuid().ToString("N");
        Execute("INSERT INTO commands(id,name,arguments,state,created) VALUES($id,$name,$args,'queued',$at)",("id",id),("name",name),("args",JsonSerializer.Serialize(arguments)),("at",DateTimeOffset.UtcNow.ToString("O")));
        return id;
    }
    public Dictionary<string,object?>? NextQueuedCommand() => Query("""
        SELECT * FROM commands WHERE state='queued'
        ORDER BY CASE WHEN name IN ('queue','video-queue') THEN 0 ELSE 1 END,created
        LIMIT 1
        """).FirstOrDefault();
    public void InterruptRunningVideoBackfills()
    {
        var now=DateTimeOffset.UtcNow.ToString("O");
        Execute("UPDATE backfill_jobs SET state='interrupted',updated=$now,error='Service restarted during history scan' WHERE media_kind='Video' AND state='running'",("now",now));
    }
    public (int Commands,int Videos) RecoverOrphanedWork()
    {
        // The Worker calls this only between commands. A failed SQLite write
        // during command cleanup can otherwise leave a durable `running` row
        // that prevents the scheduler from ever queueing that task again.
        using var db=Open();using var transaction=db.BeginTransaction();
        var now=DateTimeOffset.UtcNow.ToString("O");
        using var command=db.CreateCommand();command.Transaction=transaction;
        command.CommandText="UPDATE commands SET state='interrupted',finished=$now,error='Command cleanup interrupted; retry is safe' WHERE state='running'";
        command.Parameters.AddWithValue("$now",now);
        int commands=command.ExecuteNonQuery();
        command.CommandText="""
            UPDATE media_assets SET state=CASE WHEN wanted=1 THEN 'wanted' ELSE 'cancelled' END,
                retry_after=0,error='Interrupted video transfer recovered'
            WHERE media_kind='Video' AND state='downloading' AND saved_path IS NULL AND acquired IS NULL
            """;
        int videos=command.ExecuteNonQuery();
        command.CommandText="UPDATE backfill_jobs SET state='interrupted',updated=$now,error='Interrupted history scan recovered' WHERE media_kind='Video' AND state='running'";
        command.ExecuteNonQuery();
        transaction.Commit();
        return (commands,videos);
    }
    public int ResumeCancelledVideos(int creatorId) => Execute("""
        UPDATE media_assets SET state='wanted',wanted=1,retry_after=0,error=NULL
        WHERE media_kind='Video' AND state='cancelled'
          AND recording_key IN (SELECT a.key FROM assets a JOIN creators c ON c.name=a.creator
                                WHERE c.id=$id AND c.monitor_video=1)
        """,("id",creatorId));
    public int EnqueueResumableVideoBackfills(TimeSpan failedRetryDelay)
    {
        var cutoff=DateTimeOffset.UtcNow.Subtract(failedRetryDelay).ToString("O");
        int queued=0;
        foreach(var job in Query("""
            SELECT b.creator_id FROM backfill_jobs b JOIN creators c ON c.id=b.creator_id
            WHERE b.media_kind='Video' AND c.monitor_video=1
              AND (b.state='interrupted' OR (b.state='failed' AND b.updated<=$cutoff))
            ORDER BY b.updated
            """,("cutoff",cutoff)))
        {
            int creatorId=Convert.ToInt32(job["creator_id"]);
            if(Query("""
                SELECT id FROM commands WHERE name='video-backfill' AND state IN ('queued','running')
                  AND CAST(json_extract(arguments,'$.creatorId') AS INTEGER)=$creator
                LIMIT 1
                """,("creator",creatorId)).Count>0)continue;
            Enqueue("video-backfill",new {creatorId});queued++;
        }
        return queued;
    }
    public int EnqueueMonitoredVideoBackfills()
    {
        int queued=0;
        foreach(var creator in Query("""
            SELECT c.id FROM creators c WHERE c.monitor_video=1
              AND NOT EXISTS(SELECT 1 FROM commands q WHERE q.name='video-backfill'
                             AND q.state IN ('queued','running')
                             AND CAST(json_extract(q.arguments,'$.creatorId') AS INTEGER)=c.id)
              AND NOT EXISTS(SELECT 1 FROM backfill_jobs b WHERE b.creator_id=c.id
                             AND b.media_kind='Video' AND b.state='completed')
            """))
        {
            Enqueue("video-backfill",new {creatorId=Convert.ToInt32(creator["id"])});queued++;
        }
        return queued;
    }
    public string Backup()
    {
        string path=System.IO.Path.Combine(Root,"backups",$"asmarr-{DateTimeOffset.UtcNow:yyyyMMddTHHmmssfffZ}.db");
        using var source=Open(); using var dest=new SqliteConnection($"Data Source={path}"); dest.Open(); source.BackupDatabase(dest); return path;
    }
    public bool TryAcquireLease(string name,string owner,TimeSpan ttl)
    {
        var now=DateTimeOffset.UtcNow;
        return Execute("INSERT INTO task_locks(name,owner,expires) VALUES($name,$owner,$expiry) ON CONFLICT(name) DO UPDATE SET owner=excluded.owner,expires=excluded.expires WHERE task_locks.expires<$now",("name",name),("owner",owner),("expiry",now.Add(ttl).ToString("O")),("now",now.ToString("O")))==1;
    }
    public bool RenewLease(string name,string owner,TimeSpan ttl)=>Execute("UPDATE task_locks SET expires=$expiry WHERE name=$name AND owner=$owner",("name",name),("owner",owner),("expiry",DateTimeOffset.UtcNow.Add(ttl).ToString("O")))==1;
    public void ReleaseLease(string name,string owner)=>Execute("DELETE FROM task_locks WHERE name=$name AND owner=$owner",("name",name),("owner",owner));
}
