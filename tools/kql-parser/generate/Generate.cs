// Writes the C# files that Kusto.Language's templates (*.tt) produce in Microsoft's own build, with the same
// generators from the same source. Argument: the source's Kusto.Language folder.
using System;
using System.IO;
using Kusto.Language.Generator;
using Kusto.Language.Generators;

static class Generate
{
    static void Main(string[] args)
    {
        File.WriteAllText(Path.Combine(args[0], "Syntax", "CodeGen", "GeneratedSyntaxNodes.cs"),
            SyntaxNodeGenerator.Generate(SyntaxNodeInfos.All, SyntaxNodeInfos.KnownTypes));
        Commands(args[0], "AriaBridge", typeof(AriaBridgeCommandInfos));
        Commands(args[0], "ClusterManager", typeof(ClusterManagerCommandInfos));
        Commands(args[0], "DataManager", typeof(DataManagerCommandInfos));
        Commands(args[0], "Engine", typeof(EngineCommandInfos));
    }

    static void Commands(string root, string name, Type infos)
    {
        string folder = Path.Combine(root, "Parser", "CodeGen");
        File.WriteAllText(Path.Combine(folder, name + "Commands.cs"), new CommandGenerator().GenerateSymbols(name + "Commands", infos));
        File.WriteAllText(Path.Combine(folder, name + "CommandGrammar.cs"), new CommandGenerator().GenerateParser(name + "CommandGrammar", infos));
    }
}
