using System.Text.Json;
using MinutoUtil.Core.Cloud;
using MinutoUtil.Core.Video;

namespace MinutoUtil.Core.Quiz;

/// <summary>
/// One "guess the game" quiz video for a quiz channel (config "quiz"): tools/quiz/build_quiz.py picks the rounds from
/// the catalog, skipping every picture an earlier video showed (the usage log), and tools/quiz/make_quiz.py renders
/// video.mp4, its cover and a clue/reveal sheet. The run folder then holds what the rest of the flow reads:
/// video.mp4, metadata.json, thumbnail.jpg and contact-sheet.png (Telegram review, the release, publish).
/// </summary>
public sealed class QuizRun(QuizOptions options, VideoOptions video, string root)
{
    public const string ArticlePrefix = "quiz-";

    /// <summary>The formats tools/quiz knows. One per video.</summary>
    public static readonly IReadOnlyList<string> KnownFormats = ["crop", "novowels", "emoji", "clues", "complete", "silhouette", "versus"];

    private string Tools => Path.Combine(root, "tools");
    private string QuizFolder => Path.GetFullPath(Path.Combine(root, options.Folder));

    /// <summary>The run's article for a format ("quiz-crop"), so the state branch and Telegram show which quiz it is.</summary>
    public static string ArticleFor(string format) => ArticlePrefix + format;

    /// <summary>The format of a quiz run's article, or null for any other article.</summary>
    public static string? FormatOf(string? article) =>
        article is not null && article.StartsWith(ArticlePrefix, StringComparison.OrdinalIgnoreCase)
        && KnownFormats.FirstOrDefault(f => string.Equals(f, article[ArticlePrefix.Length..], StringComparison.OrdinalIgnoreCase)) is { } format
            ? format
            : null;

    /// <summary>
    /// The next format in quiz.formats: the list is taken in order, one quiz run after another (failed and rejected
    /// runs count too, so a format that failed is not tried again at once).
    /// </summary>
    public static string NextFormat(QuizOptions options, IEnumerable<RunRecord> runs)
    {
        if (options.Formats.Count == 0) throw new InvalidDataException("quiz.formats is empty.");
        return options.Formats[runs.Count(r => FormatOf(r.Article) is not null) % options.Formats.Count];
    }

    /// <summary>
    /// Renders the quiz into the folder. A folder that already has quiz.json (a re-render) keeps its rounds, so the
    /// same pictures come back and nothing more is marked as used.
    /// </summary>
    public async Task<RunResult> RunAsync(string folder, string format, string usedPath, CancellationToken ct)
    {
        if (!KnownFormats.Contains(format)) throw new ArgumentException($"Unknown quiz format \"{format}\" (known: {string.Join(", ", KnownFormats)}).");
        var catalog = Path.Combine(QuizFolder, "catalog.json");
        if (!File.Exists(catalog)) throw new FileNotFoundException($"The quiz catalog is missing: {catalog}.");
        var quizPath = Path.Combine(folder, "quiz.json");
        var count = options.RoundsFor(format);
        if (!File.Exists(quizPath))
        {
            Directory.CreateDirectory(Path.GetDirectoryName(Path.GetFullPath(usedPath))!);
            var built = await ProcessRunner.RunCheckedAsync("uv",
                ["run", "--quiet", "--no-project", Path.Combine("quiz", "build_quiz.py"), "--catalog", catalog, "--type", format,
                 "--count", count.ToString(System.Globalization.CultureInfo.InvariantCulture), "--out", quizPath, "--used", Path.GetFullPath(usedPath)],
                Tools, TimeSpan.FromMinutes(2), ct);
            Log.Info($"quiz: {built.StandardOutput.Trim()}");
        }
        var quiz = JsonSerializer.Deserialize<QuizFile>(await File.ReadAllTextAsync(quizPath, ct), Json.Options)
            ?? throw new InvalidDataException($"{quizPath} is empty.");
        if (quiz.Rounds.Count == 0) throw new InvalidDataException($"The catalog has no {format} rounds left.");
        if (quiz.Rounds.Count < count) Log.Warn($"quiz: only {quiz.Rounds.Count} {format} rounds left (wanted {count}); add games to the catalog");

        var videoPath = Path.Combine(folder, "video.mp4");
        var sheet = Path.Combine(folder, "contact-sheet.png");
        await ProcessRunner.RunCheckedAsync("uv",
            ["run", "--quiet", "--no-project", Path.Combine("quiz", "make_quiz.py"), "--quiz", quizPath, "--base", QuizFolder,
             "--preview", sheet, "--out", videoPath],
            Tools, TimeSpan.FromMinutes(30), ct);
        // make_quiz writes video.cover.jpg (the first clue under a big "?") and a caption; the cover is the thumbnail.
        var cover = Path.Combine(folder, "video.cover.jpg");
        var thumbnail = Path.Combine(folder, Thumbnail.FileName);
        if (File.Exists(cover)) File.Move(cover, thumbnail, overwrite: true);
        File.Delete(Path.Combine(folder, "video.caption.txt"));
        File.Delete(Path.Combine(folder, "video.sfx.wav"));  // make_quiz's audio track, already in the video

        var probe = await new Ffmpeg(video).ProbeAsync(videoPath, ct);
        if (probe.Width != video.Width || probe.Height != video.Height || !probe.HasAudio)
            throw new InvalidDataException($"The quiz video is {probe}, expected {video.Width}x{video.Height} with audio.");
        var megabytes = new FileInfo(videoPath).Length / 1024.0 / 1024.0;
        if (megabytes > video.MaxFileMegabytes)
            throw new InvalidDataException($"The quiz video is {megabytes:0.0} MB, over video.maxFileMegabytes ({video.MaxFileMegabytes}).");

        var metadata = Metadata(quiz, format, probe.Duration);
        await File.WriteAllTextAsync(Path.Combine(folder, "metadata.json"), JsonSerializer.Serialize(metadata, Json.Options), ct);
        Log.Info($"quiz: {format}, {quiz.Rounds.Count} rounds, {probe}, {megabytes:0.0} MB");
        return new RunResult(folder, videoPath, sheet, probe.Duration, metadata.Voice, probe, null);
    }

    /// <summary>
    /// The copy for Telegram, YouTube and TikTok. TikTok's caption is the title, the first paragraph and the hashtags,
    /// so the first paragraph is the call to comment; the credits follow (official trailers and Steam pages).
    /// </summary>
    internal VideoMetadata Metadata(QuizFile quiz, string format, double duration)
    {
        var title = string.Join(" ", quiz.Title.Select(t => t.Trim())).Trim();
        var credits = quiz.Credits.Select(c => new MediaCredit(c.Title, c.Author, "material oficial de divulgação",
            c.Kind == "trailer" ? "YouTube" : "Steam", c.Url, c.Kind, "")).ToList();
        var lines = new List<string> { "Quantos você acertou? Comenta aí e diz qual jogo quer na parte 2!", "" };
        if (credits.Count > 0)
        {
            lines.Add("Imagens: trailers oficiais e páginas da Steam dos jogos.");
            lines.Add("Créditos:");
            lines.AddRange(quiz.Credits.Select(c => c.Kind == "trailer"
                ? $"- {c.Game}: {c.Title} ({c.Author}) {c.Url}"
                : $"- {c.Game}: imagem da página da Steam {c.Url}"));
            lines.Add("");
        }
        lines.Add(string.Join(" ", options.Hashtags.Select(h => "#" + h)));
        return new VideoMetadata(title, string.Join("\n", lines), options.Hashtags, duration, "sem voz", $"quiz {format}", credits, []);
    }
}

/// <summary>The parts of build_quiz.py's quiz.json this side reads.</summary>
internal sealed record QuizFile
{
    public IReadOnlyList<string> Title { get; init; } = [];
    public IReadOnlyList<JsonElement> Rounds { get; init; } = [];
    public IReadOnlyList<QuizCredit> Credits { get; init; } = [];
}

internal sealed record QuizCredit
{
    public string Game { get; init; } = "";
    public string Kind { get; init; } = "";
    public string Author { get; init; } = "";
    public string Title { get; init; } = "";
    public string Url { get; init; } = "";
}
