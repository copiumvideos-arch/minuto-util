using System.Text.Json;
using MinutoUtil.Core;
using MinutoUtil.Core.Cloud;
using MinutoUtil.Core.Quiz;
using Xunit;

namespace MinutoUtil.Tests;

/// <summary>
/// The quiz channel: format rotation, the run's article, and a real render through tools/quiz (uv, Pillow, FFmpeg)
/// from a small generated catalog, checking the files the cloud flow reads and that pictures never repeat.
/// </summary>
public sealed class QuizTests
{
    [Fact]
    public void A_quiz_article_names_its_format()
    {
        Assert.Equal("quiz-emoji", QuizRun.ArticleFor("emoji"));
        Assert.Equal("versus", QuizRun.FormatOf("quiz-versus"));
        Assert.Equal("crop", QuizRun.FormatOf("Quiz-Crop"));
        Assert.Null(QuizRun.FormatOf("quiz-mixed"));
        Assert.Null(QuizRun.FormatOf("The Witcher 3: Wild Hunt"));
        Assert.Null(QuizRun.FormatOf(null));
    }

    [Fact]
    public void The_runs_take_the_formats_in_order_and_start_over()
    {
        var options = new QuizOptions { Formats = ["crop", "emoji", "crop", "versus"] };
        var runs = new List<RunRecord>();
        var made = new List<string>();
        for (var i = 0; i < 6; i++)
        {
            var format = QuizRun.NextFormat(options, runs);
            made.Add(format);
            runs.Add(Run($"20261129-{i:00}00", QuizRun.ArticleFor(format)));
            // A narrated run from before the quiz does not move the rotation.
            runs.Add(Run($"20261129-{i:00}30", "Elden Ring"));
        }
        Assert.Equal(["crop", "emoji", "crop", "versus", "crop", "emoji"], made);
    }

    [Fact]
    public void Profissao_spoiler_is_a_quiz_channel_with_known_formats_and_a_catalog()
    {
        var root = TestPaths.RepositoryRoot;
        var config = Channel.Load(root, "profissao-spoiler").Config;
        var quiz = Assert.IsType<QuizOptions>(config.Quiz);
        Assert.NotEmpty(quiz.Formats);
        Assert.All(quiz.Formats, f => Assert.Contains(f, QuizRun.KnownFormats));
        Assert.True(File.Exists(Path.Combine(root, quiz.Folder, "catalog.json")));
        Assert.True(File.Exists(Path.Combine(root, quiz.Folder, "assets-version.txt")));
        Assert.True(File.Exists(Path.Combine(root, "assets", "fonts", "NotoColorEmoji.ttf")));
        // Minuto Útil stays a narrated channel.
        Assert.Null(Channel.Load(root, "minuto-util").Config.Quiz);
    }

    [Fact]
    public async Task Renders_a_quiz_with_the_files_the_cloud_reads_and_never_shows_a_picture_twice()
    {
        using var temp = new TempFolder();
        var quizFolder = Path.Combine(temp.Path, "quiz");
        await WriteCatalogAsync(quizFolder);
        var options = new QuizOptions { Folder = quizFolder, Formats = ["crop"], Rounds = 3 };
        var run = new QuizRun(options, new VideoOptions(), TestPaths.RepositoryRoot);
        var used = Path.Combine(temp.Path, "state", "quiz-used.json");

        var first = Path.Combine(temp.Path, "run1");
        Directory.CreateDirectory(first);
        var result = await run.RunAsync(first, "crop", used, CancellationToken.None);

        Assert.Equal((1080, 1920), (result.Probe.Width, result.Probe.Height));
        Assert.True(result.Probe.HasAudio);
        foreach (var file in new[] { "video.mp4", "metadata.json", "thumbnail.jpg", "contact-sheet.png", "quiz.json" })
            Assert.True(File.Exists(Path.Combine(first, file)), $"{file} is missing");
        Assert.False(File.Exists(Path.Combine(first, "video.sfx.wav")));
        Assert.False(File.Exists(Path.Combine(first, "video.cover.jpg")));
        var metadata = JsonSerializer.Deserialize<VideoMetadata>(File.ReadAllText(Path.Combine(first, "metadata.json")), Json.Options)!;
        Assert.Equal("Você reconhece o JOGO por um PEDAÇO da imagem?", metadata.Title);
        Assert.StartsWith("Quantos você acertou?", metadata.Description);
        Assert.Contains("store.steampowered.com/app/101/", metadata.Description);
        Assert.Equal(3, metadata.Media.Count);
        Assert.Equal(result.Duration, metadata.DurationSeconds);

        // The second video draws only pictures the first did not show, and the log has both sets.
        var second = Path.Combine(temp.Path, "run2");
        Directory.CreateDirectory(second);
        await run.RunAsync(second, "crop", used, CancellationToken.None);
        var shown1 = Images(first);
        var shown2 = Images(second);
        Assert.Equal(3, shown1.Count);
        Assert.Equal(3, shown2.Count);
        Assert.Empty(shown1.Intersect(shown2));
        var log = JsonDocument.Parse(File.ReadAllText(used)).RootElement.GetProperty("images").EnumerateArray().Select(e => e.GetString()).ToHashSet();
        Assert.True(log.SetEquals(shown1.Concat(shown2)));

        // A re-render of a folder keeps its rounds and marks nothing more as used.
        File.Delete(Path.Combine(first, "video.mp4"));
        await run.RunAsync(first, "crop", used, CancellationToken.None);
        Assert.Equal(shown1, Images(first));
        Assert.Equal(6, JsonDocument.Parse(File.ReadAllText(used)).RootElement.GetProperty("images").GetArrayLength());
    }

    private static RunRecord Run(string tag, string article) =>
        new() { Tag = tag, Article = article, Topic = "Quiz", Status = RunStatus.Published, UpdatedAt = DateTimeOffset.UtcNow };

    private static HashSet<string> Images(string folder) =>
        JsonDocument.Parse(File.ReadAllText(Path.Combine(folder, "quiz.json"))).RootElement.GetProperty("rounds")
            .EnumerateArray().Select(r => r.GetProperty("image").GetString()!).ToHashSet();

    /// <summary>Three games with two generated screenshots each, one crop per screenshot.</summary>
    private static async Task WriteCatalogAsync(string folder)
    {
        var games = new List<object>();
        for (var g = 0; g < 3; g++)
        {
            var appid = 101 + g;
            var dir = Path.Combine(folder, "images", appid.ToString());
            Directory.CreateDirectory(dir);
            var crops = new List<object>();
            for (var k = 0; k < 2; k++)
            {
                await Generated.ImageAsync(Path.Combine(dir, $"0{k}.jpg"), 1920, 1080, k == 0 ? "testsrc2" : "smptebars");
                crops.Add(new { image = $"images/{appid}/0{k}.jpg", center = new[] { 600 + 300 * k, 500 }, width = 500, difficulty = 1 + k });
            }
            games.Add(new { id = $"game-{g}", name = $"Jogo {g}", appid, date = $"201{g}-01-01", reveal = $"images/{appid}/00.jpg", crops });
        }
        await File.WriteAllTextAsync(Path.Combine(folder, "catalog.json"), JsonSerializer.Serialize(new { games }));
    }
}
