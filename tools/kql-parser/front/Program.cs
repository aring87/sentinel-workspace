// Reads one query per line (base64, UTF-8) and answers with what Microsoft's KQL parser finds in it: one line per
// problem (start, length, syntax or meaning, and base64 message, separated by tabs), then a line with a single dot.
// It reads the text only: no files, no network, no tables. sentinel_app/kql_parser.py keeps it running.
using System;
using System.Collections.Generic;
using System.Text;
using Kusto.Language;

static class Program
{
    static int Main()
    {
        while (true)
        {
            string line = Console.In.ReadLine();
            if (line == null) return 0;
            try
            {
                var code = KustoCode.ParseAndAnalyze(Encoding.UTF8.GetString(Convert.FromBase64String(line)));
                var syntax = new HashSet<Diagnostic>(code.GetSyntaxDiagnostics());
                foreach (var found in code.GetDiagnostics())
                    Console.Out.WriteLine(string.Join("\t", found.Start, found.Length, syntax.Contains(found) ? "syntax" : "meaning",
                        Convert.ToBase64String(Encoding.UTF8.GetBytes(found.Message ?? ""))));
            }
            catch (Exception error)
            {
                Console.Out.WriteLine("!\t" + Convert.ToBase64String(Encoding.UTF8.GetBytes(error.GetType().Name)));
            }
            Console.Out.WriteLine(".");
            Console.Out.Flush();
        }
    }
}
