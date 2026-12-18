// Компилируется напрямую csc из SDK. Исходники проекта остаются только в памяти:
// нет Emit, загрузки сборок из проекта, Workspace, генераторов или анализаторов.
using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text.Json;
using System.Text.RegularExpressions;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp;
using Microsoft.CodeAnalysis.CSharp.Syntax;

record Project(int[] Files, int[] Refs, bool Implicit);
record Input(string[] Files, Project[] Projects, string DI);

static class Graph
{
    const int MaxNodes = 80000, MaxEdges = 250000;
    static readonly List<object[]> Nodes = new();
    static readonly List<object[]> Links = new();
    static readonly HashSet<(int, int, string)> Edges = new();
    static readonly Dictionary<(SyntaxTree, int), int> Ids = new();
    static readonly Dictionary<SyntaxTree, int> Files = new();
    static readonly Dictionary<SyntaxTree, int> Projects = new();
    static readonly Dictionary<int, List<(int Project, INamedTypeSymbol Impl)>> Implementations = new();
    static readonly List<(int Owner, int Project, IMethodSymbol Method)> Dispatch = new();
    static readonly HashSet<string> SetNames = new();
    static readonly HashSet<int> Sets = new();
    static readonly List<(int Entity, SyntaxNode Site, string Name)> Conventions = new();
    static readonly HashSet<int> Mapped = new();
    static readonly Dictionary<(int, string), int> Tables = new();
    static readonly List<(int Owner, SyntaxNode Site, string Name, bool Bound)> Migrations = new();
    static Project[] Scopes;
    static bool Truncated;

    static int Add(SyntaxNode site, string label)
    {
        if (Nodes.Count >= MaxNodes || label.Length > 180) { Truncated = true; return -1; }
        var lines = site.GetLocation().GetLineSpan(); // физические строки, не #line
        Nodes.Add(new object[] { Files[site.SyntaxTree], lines.StartLinePosition.Line + 1,
                                  lines.EndLinePosition.Line + 1, site.SpanStart, label });
        return Nodes.Count - 1;
    }

    static void Edge(int from, int to, string relation, bool bound = true)
    {
        if (from < 0 || to < 0 || from == to) return;
        if (Links.Count >= MaxEdges) { Truncated = true; return; }
        if (!bound) relation += "_inferred";
        if (Edges.Add((from, to, relation))) Links.Add(new object[] { from, to, relation });
    }

    static int Id(ISymbol symbol)
    {
        if (symbol is null || symbol is IErrorTypeSymbol) return -1;
        if (symbol is IMethodSymbol method)
        {
            if (method.ReducedFrom != null) symbol = method.ReducedFrom;
            if (method.MethodKind == MethodKind.Constructor && method.IsImplicitlyDeclared)
                return Id(method.ContainingType);
        }
        var decl = symbol.OriginalDefinition.DeclaringSyntaxReferences.FirstOrDefault();
        if (decl == null || !Files.ContainsKey(decl.SyntaxTree)) return -1;
        var key = (decl.SyntaxTree, decl.Span.Start);
        if (Ids.TryGetValue(key, out int id)) return id;
        var site = decl.GetSyntax();
        var name = symbol switch {
            IMethodSymbol { MethodKind: MethodKind.Constructor } => symbol.ContainingType.Name + "()",
            IMethodSymbol => symbol.Name.Split('.').Last() + "()",
            _ => symbol.Name
        };
        id = Add(site, name);
        Ids[key] = id;
        if (symbol is IMethodSymbol) Edge(Id(symbol.ContainingType), id, "method");
        return id;
    }

    static int Owner(SemanticModel model, SyntaxNode site)
    {
        var owner = model.GetEnclosingSymbol(site.SpanStart);
        while (owner is IMethodSymbol { MethodKind: MethodKind.AnonymousFunction })
            owner = owner.ContainingSymbol;
        if (owner is IMethodSymbol { AssociatedSymbol: ISymbol prop }) owner = prop;
        return Id(owner);
    }

    static bool Known(ISymbol symbol) => symbol != null && symbol is not IErrorTypeSymbol;

    static bool Is(ITypeSymbol type, params string[] names)
    {
        for (var t = type; t != null; t = t.BaseType)
            if (names.Contains(t.Name)) return true;
        return type != null && type.AllInterfaces.Any(i => names.Contains(i.Name));
    }

    static string Literal(ExpressionSyntax expression)
    {
        if (expression is not LiteralExpressionSyntax { Token.Value: string value }) return null;
        return value.Length <= 100 && Regex.IsMatch(value, @"\A[\p{L}_][\p{L}\p{Nd}_.$-]*\z") ? value : null;
    }

    static string TableName(SeparatedSyntaxList<ArgumentSyntax> args, string key, int position, bool positionalSchema = false)
    {
        var arg = args.FirstOrDefault(a => a.NameColon?.Name.Identifier.ValueText == key);
        if (arg == null && position < args.Count && args[position].NameColon == null) arg = args[position];
        var name = Literal(arg?.Expression);
        var schema = Literal(args.FirstOrDefault(a => a.NameColon?.Name.Identifier.ValueText == "schema")?.Expression);
        if (schema == null && positionalSchema && args.Count > 1 && args[1].NameColon == null)
            schema = Literal(args[1].Expression);
        return name != null && schema != null ? schema + "." + name : name;
    }

    static int Table(SyntaxNode site, string name)
    {
        var key = (Projects[site.SyntaxTree], name);
        if (!Tables.TryGetValue(key, out var id)) Tables[key] = id = Add(site, "Table " + name);
        return id;
    }

    static void Map(int entity, SyntaxNode site, string name, bool bound)
    {
        if (entity < 0 || name == null) return;
        Mapped.Add(entity);
        Edge(entity, Table(site, name), "ef_table", bound);
    }

    static void Declare(SemanticModel model, TypeDeclarationSyntax declaration)
    {
        var type = model.GetDeclaredSymbol(declaration);
        if (type == null) return;
        int id = Id(type);
        foreach (var ctor in type.InstanceConstructors.Where(c => !c.IsImplicitlyDeclared))
            foreach (var parameter in ctor.Parameters)
                if (parameter.Type.TypeKind == TypeKind.Interface || Is(parameter.Type, "DbContext"))
                    Edge(id, Id(parameter.Type), "references");
        foreach (var contract in type.Interfaces) Edge(id, Id(contract), "implements");
        foreach (var attr in declaration.AttributeLists.SelectMany(list => list.Attributes))
        {
            if (attr.Name.ToString().Split('.').Last() is not ("Table" or "TableAttribute") ||
                attr.ArgumentList is not { Arguments.Count: > 0 } args) continue;
            var name = Literal(args.Arguments[0].Expression);
            var schema = Literal(args.Arguments.FirstOrDefault(a => a.NameEquals?.Name.Identifier.ValueText == "Schema")?.Expression);
            if (name != null) Map(id, attr, schema == null ? name : schema + "." + name,
                                  model.GetSymbolInfo(attr).Symbol != null);
        }
        if (declaration.BaseList == null) return;
        foreach (var baseType in declaration.BaseList.Types)
        {
            if (model.GetTypeInfo(baseType.Type).Type is not INamedTypeSymbol contract ||
                contract.Name is not ("IRequestHandler" or "ICommandHandler" or "IQueryHandler" or "INotificationHandler") ||
                contract.TypeArguments.Length == 0) continue;
            var request = contract.TypeArguments[0];
            foreach (var method in type.GetMembers().OfType<IMethodSymbol>())
            {
                if (method.Name.Split('.').Last() is not ("Handle" or "HandleAsync" or "Execute" or "ExecuteAsync") ||
                    method.Parameters.Length == 0 ||
                    !SymbolEqualityComparer.Default.Equals(method.Parameters[0].Type, request)) continue;
                Edge(Id(request), Id(method), "mediatr_handler", Known(contract));
            }
        }
    }

    static void DbSet(SemanticModel model, PropertyDeclarationSyntax property)
    {
        var member = model.GetDeclaredSymbol(property);
        if (member?.Type is not INamedTypeSymbol { Name: "DbSet", TypeArguments.Length: 1 } set) return;
        int id = Id(member), entity = Id(set.TypeArguments[0]);
        Sets.Add(id);
        SetNames.Add(member.Name);
        Edge(Id(member.ContainingType), id, "ef_dbset", Known(set));
        Edge(id, entity, "ef_entity", Known(set));
        Conventions.Add((entity, property, member.Name));
    }

    static void Register(SemanticModel model, InvocationExpressionSyntax call, SimpleNameSyntax name,
                         ITypeSymbol receiver, IMethodSymbol method)
    {
        var args = call.ArgumentList.Arguments;
        var bound = method != null && (Is(method.ContainingType, "IServiceCollection") ||
                    method.Parameters.Any(p => Is(p.Type, "IServiceCollection")) ||
                    Is(method.ReceiverType, "IServiceCollection"));
        if (!bound && !Is(receiver, "IServiceCollection", "ServiceCollection"))
        {
            var chain = (call.Expression as MemberAccessExpressionSyntax)?.Expression;
            while (chain is InvocationExpressionSyntax { Expression: MemberAccessExpressionSyntax previous })
                chain = previous.Expression;
            if (chain == null || (chain is not MemberAccessExpressionSyntax { Name.Identifier.ValueText: "Services" } &&
                !Is(model.GetTypeInfo(chain).Type, "IServiceCollection", "ServiceCollection"))) return;
        }
        ITypeSymbol service = null, concrete = null;
        if (name is GenericNameSyntax generic)
        {
            var types = generic.TypeArgumentList.Arguments;
            service = model.GetTypeInfo(types[0]).Type;
            if (types.Count > 1) concrete = model.GetTypeInfo(types[1]).Type;
        }
        else if (args.Count >= 2 && args[0].Expression is TypeOfExpressionSyntax a && args[1].Expression is TypeOfExpressionSyntax b)
        {
            service = model.GetTypeInfo(a.Type).Type;
            concrete = model.GetTypeInfo(b.Type).Type;
        }
        if (concrete == null && args.Count > 0)
        {
            var value = args.Last().Expression;
            if (value is LambdaExpressionSyntax { Body: ExpressionSyntax body }) value = body;
            concrete = model.GetTypeInfo(value).Type;
        }
        if (concrete is not INamedTypeSymbol impl || service is not INamedTypeSymbol contract) return;
        int key = Id(contract);
        if (key < 0 || Id(impl) < 0 || !impl.AllInterfaces.Contains(contract, SymbolEqualityComparer.Default)) return;
        Edge(key, Id(impl), "di_registers", bound);
        if (!Implementations.TryGetValue(key, out var list)) Implementations[key] = list = new();
        int project = Projects[call.SyntaxTree];
        if (list.Count < 64 && !list.Any(x => x.Project == project && SymbolEqualityComparer.Default.Equals(x.Impl, impl)))
            list.Add((project, impl));
    }

    static void Invocation(SemanticModel model, InvocationExpressionSyntax call)
    {
        var target = model.GetSymbolInfo(call).Symbol as IMethodSymbol;
        var member = call.Expression as MemberAccessExpressionSyntax;
        var name = member?.Name ?? call.Expression as SimpleNameSyntax ?? (call.Expression as MemberBindingExpressionSyntax)?.Name;
        int owner = Owner(model, call);
        if (target != null)
        {
            Edge(owner, Id(target), "calls_roslyn");
            if (target.ContainingType?.TypeKind == TypeKind.Interface && Id(target) >= 0)
                Dispatch.Add((owner, Projects[call.SyntaxTree], target));
        }
        if (name == null) return;
        var args = call.ArgumentList.Arguments;
        var verb = name.Identifier.ValueText;
        ITypeSymbol Receiver() => member == null ? target?.ReceiverType : model.GetTypeInfo(member.Expression).Type;
        switch (verb)
        {
            case "AddScoped": case "AddTransient": case "AddSingleton":
            case "TryAddScoped": case "TryAddTransient": case "TryAddSingleton":
                Register(model, call, name, Receiver(), target?.ReducedFrom ?? target);
                break;
            case "Send": case "SendAsync": case "Publish": case "Dispatch": case "DispatchAsync":
            case "Query": case "QueryAsync": case "Execute": case "ExecuteAsync":
                if (args.Count > 0 && Is(Receiver(), "IMediator", "ISender", "IPublisher", "Mediator", "ICommandBus",
                                        "IQueryBus", "ICommandDispatcher", "IQueryDispatcher", "IDispatcher"))
                    Edge(owner, Id(model.GetTypeInfo(args[0].Expression).Type), "mediatr_send", target != null);
                break;
            case "Set":
                if (name is GenericNameSyntax set && Is(Receiver(), "DbContext"))
                    Edge(owner, Id(model.GetTypeInfo(set.TypeArgumentList.Arguments[0]).Type), "ef_access", target != null);
                break;
            case "ToTable":
                ITypeSymbol entity = null;
                if (member?.Expression is InvocationExpressionSyntax {
                    Expression: MemberAccessExpressionSyntax { Name: GenericNameSyntax { Identifier.ValueText: "Entity" } generic } })
                    entity = model.GetTypeInfo(generic.TypeArgumentList.Arguments[0]).Type;
                else if (Receiver() is INamedTypeSymbol { Name: "EntityTypeBuilder", TypeArguments.Length: 1 } builder)
                    entity = builder.TypeArguments[0];
                Map(Id(entity), call, TableName(args, "name", 0, positionalSchema: true), target != null);
                break;
            case "CreateTable": case "DropTable": case "RenameTable": case "AlterTable":
            case "AddColumn": case "DropColumn": case "RenameColumn": case "AlterColumn":
            case "CreateIndex": case "DropIndex": case "AddForeignKey": case "DropForeignKey":
            case "InsertData": case "UpdateData": case "DeleteData":
                if (!Is(Receiver(), "MigrationBuilder")) break;
                bool table = verb.EndsWith("Table", StringComparison.Ordinal);
                var tableName = TableName(args, table ? "name" : "table", table || verb.EndsWith("Data") ? 0 : 1);
                if (tableName != null) Migrations.Add((owner, call, tableName, target != null));
                break;
        }
    }

    static void Connect()
    {
        // Контейнеры независимых приложений могут регистрировать разные реализации общего интерфейса.
        foreach (var (owner, caller, method) in Dispatch)
            if (Implementations.TryGetValue(Id(method.ContainingType), out var implementations))
                foreach (var (project, impl) in implementations)
                    if (project == caller || Scopes[project].Refs.Contains(caller) || Scopes[caller].Refs.Contains(project))
                        Edge(owner, Id(impl.FindImplementationForInterfaceMember(method)), "calls_inferred");
        foreach (var (entity, site, name) in Conventions)
            if (entity >= 0 && !Mapped.Contains(entity)) Edge(entity, Table(site, name), "ef_table", false);
        foreach (var (owner, site, name, bound) in Migrations)
        {
            int project = Projects[site.SyntaxTree];
            if (!Tables.TryGetValue((project, name), out int table))
            {
                var candidates = Scopes[project].Refs.Select(p => Tables.GetValueOrDefault((p, name), -1))
                    .Where(n => n >= 0).Take(2).ToArray();
                table = candidates.Length == 1 ? candidates[0] : Table(site, name);
            }
            Edge(owner, table, "ef_migration", bound);
        }
    }

    static void Main()
    {
        var input = JsonSerializer.Deserialize<Input>(Console.OpenStandardInput());
        Scopes = input.Projects;
        var framework = ((string)AppContext.GetData("TRUSTED_PLATFORM_ASSEMBLIES")).Split(Path.PathSeparator)
            .Where(p => Path.GetFileName(p).StartsWith("System.") || Path.GetFileName(p) == "netstandard.dll")
            .Select(p => MetadataReference.CreateFromFile(p)).ToList();
        if (input.DI != null) framework.Add(MetadataReference.CreateFromFile(input.DI));
        var projects = new List<MetadataReference>();
        var models = new List<SemanticModel>();
        foreach (var project in Scopes)
        {
            var trees = new List<SyntaxTree>();
            foreach (var index in project.Files)
            {
                var tree = CSharpSyntaxTree.ParseText(input.Files[index]);
                input.Files[index] = null;
                Files.Add(tree, index);
                Projects.Add(tree, projects.Count);
                trees.Add(tree);
            }
            if (project.Implicit) trees.Add(CSharpSyntaxTree.ParseText(
                "global using System; global using System.Collections.Generic; global using System.Linq; " +
                "global using System.IO; global using System.Threading; global using System.Threading.Tasks;"));
            var compilation = CSharpCompilation.Create("Scope" + projects.Count, trees,
                framework.Concat(project.Refs.Select(index => projects[index])),
                new CSharpCompilationOptions(OutputKind.DynamicallyLinkedLibrary));
            projects.Add(compilation.ToMetadataReference());
            foreach (var tree in trees.Where(Files.ContainsKey))
            {
                var model = compilation.GetSemanticModel(tree);
                models.Add(model);
                foreach (var node in tree.GetRoot().DescendantNodes(n => n is not BlockSyntax))
                {
                    if (node is TypeDeclarationSyntax type) Declare(model, type);
                    if (node is PropertyDeclarationSyntax property) DbSet(model, property);
                }
            }
        }
        foreach (var model in models)
        {
            foreach (var node in model.SyntaxTree.GetRoot().DescendantNodes())
            {
                if (Links.Count >= MaxEdges || Nodes.Count >= MaxNodes) { Truncated = true; break; }
                switch (node)
                {
                    case InvocationExpressionSyntax call: Invocation(model, call); break;
                    case BaseObjectCreationExpressionSyntax creation:
                        Edge(Owner(model, creation), Id(model.GetSymbolInfo(creation).Symbol), "calls_roslyn");
                        break;
                    case IdentifierNameSyntax name when SetNames.Contains(name.Identifier.ValueText):
                        if (model.GetSymbolInfo(name).Symbol is IPropertySymbol property && Sets.Contains(Id(property)))
                            Edge(Owner(model, name), Id(property), "ef_access");
                        break;
                }
            }
        }
        Connect();
        JsonSerializer.Serialize(Console.OpenStandardOutput(), new { Nodes, Links, Truncated });
    }
}
