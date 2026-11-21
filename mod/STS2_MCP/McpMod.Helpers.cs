using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Net;
using System.Runtime.CompilerServices;
using System.Text;
using System.Text.Json;
using Godot;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Entities.Merchant;
using MegaCrit.Sts2.Core.HoverTips;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Nodes.Combat;
using MegaCrit.Sts2.Core.Nodes.CommonUi;
using MegaCrit.Sts2.Core.Nodes.Events;
using MegaCrit.Sts2.Core.Nodes.GodotExtensions;
using MegaCrit.Sts2.Core.Nodes.Cards;
using MegaCrit.Sts2.Core.Nodes.Cards.Holders;
using MegaCrit.Sts2.Core.Nodes.Relics;
using MegaCrit.Sts2.Core.Nodes.Rooms;
using MegaCrit.Sts2.Core.Nodes.Screens;
using MegaCrit.Sts2.Core.Nodes.Screens.CardSelection;
using MegaCrit.Sts2.Core.Nodes.Screens.Map;
using MegaCrit.Sts2.Core.Nodes.Screens.TreasureRoomRelic;
using MegaCrit.Sts2.Core.Nodes.Rewards;
using MegaCrit.Sts2.Core.Multiplayer.Game.Lobby;

namespace STS2_MCP;

public static partial class McpMod
{
    // STS2 v0.107 removed CombatManager.IsPlayPhase. The turn phase now lives per-player on
    // PlayerCombatState.Phase, so these helpers rebuild the old semantics: we're in the play
    // phase when combat is running, it's the player side's turn, and the player is in Play.
    internal static bool IsPlayPhase(MegaCrit.Sts2.Core.Entities.Players.Player? player)
    {
        if (!IsPlayerSideTurn()) return false;
        return player?.PlayerCombatState?.Phase == MegaCrit.Sts2.Core.Combat.PlayerTurnPhase.Play;
    }

    // State-report variant: true when any player is still in the Play phase. In singleplayer
    // this is the local player; in co-op it means at least one player can still act.
    internal static bool IsPlayPhase(MegaCrit.Sts2.Core.Combat.ICombatState? combatState)
    {
        if (!IsPlayerSideTurn() || combatState == null) return false;
        foreach (var player in combatState.Players)
        {
            if (player?.PlayerCombatState?.Phase == MegaCrit.Sts2.Core.Combat.PlayerTurnPhase.Play)
                return true;
        }
        return false;
    }

    private static bool IsPlayerSideTurn()
    {
        var manager = MegaCrit.Sts2.Core.Combat.CombatManager.Instance;
        if (manager is not { IsInProgress: true }) return false;
        return manager.DebugOnlyGetState()?.CurrentSide == MegaCrit.Sts2.Core.Combat.CombatSide.Player;
    }

    private static string? SafeGetCardDescription(CardModel card, PileType pile = PileType.Hand)
    {
        try { return StripRichTextTags(card.GetDescriptionForPile(pile)).Replace("\n", " "); }
        catch { return SafeGetText(() => card.Description)?.Replace("\n", " "); }
    }

    private static CardModel? SafeBuildUpgradedCardPreview(CardModel card)
    {
        if (!card.IsUpgradable)
            return null;

        try
        {
            var preview = card.IsMutable
                ? (CardModel)card.MutableClone()
                : card.ToMutable();
            preview.UpgradeInternal();
            return preview;
        }
        catch
        {
            return null;
        }
    }

    private static string? SafeGetCardUpgradePreviewDescription(CardModel card, PileType pile = PileType.Hand)
    {
        var preview = SafeBuildUpgradedCardPreview(card);
        if (preview != null)
            return SafeGetCardDescription(preview, pile);

        return card.IsUpgradable
            ? SafeGetText(() => card.GetDescriptionForUpgradePreview())?.Replace("\n", " ")
            : null;
    }

    internal static string? SafeGetText(Func<object?> getter)
    {
        try
        {
            var result = getter();
            if (result == null) return null;
            // If it's a LocString, call GetFormattedText
            if (result is MegaCrit.Sts2.Core.Localization.LocString locString)
                return StripRichTextTags(locString.GetFormattedText());
            return result.ToString();
        }
        catch { return null; }
    }

    internal static string StripRichTextTags(string? text)
    {
        if (string.IsNullOrEmpty(text))
            return string.Empty;

        // Remove BBCode-style tags like [color=red], [/color], etc.
        // Special case: [img]res://path/to/file.png[/img] or [img=res://path/to/file.png] → [file.png]
        var sb = new StringBuilder(text.Length);
        int i = 0;
        while (i < text.Length)
        {
            if (text[i] == '[')
            {
                // Check for [img...] pattern
                if (text.AsSpan(i).StartsWith("[img", StringComparison.OrdinalIgnoreCase))
                {
                    int tagEnd = text.IndexOf(']', i);
                    if (tagEnd > i)
                    {
                        // Self-contained tag like [img=res://path/to/file.png] must be matched before scanning ahead for [/img]
                        string tagContent = text[(i + 4)..tagEnd];
                        if (tagContent.StartsWith("="))
                        {
                            string path = tagContent[1..];
                            int lastSlash = path.LastIndexOf('/');
                            string filename = lastSlash >= 0 ? path[(lastSlash + 1)..] : path;
                            sb.Append('[').Append(filename).Append(']');
                            i = tagEnd + 1;
                            continue;
                        }

                        // Check for paired [img]...[/img]
                        int closeTag = text.IndexOf("[/img]", tagEnd + 1, StringComparison.OrdinalIgnoreCase);
                        if (closeTag >= 0)
                        {
                            string path = text[(tagEnd + 1)..closeTag];
                            int lastSlash = path.LastIndexOf('/');
                            string filename = lastSlash >= 0 ? path[(lastSlash + 1)..] : path;
                            sb.Append('[').Append(filename).Append(']');
                            i = closeTag + 6; // length of "[/img]"
                            continue;
                        }
                        i = tagEnd + 1;
                        continue;
                    }
                }

                int end = text.IndexOf(']', i);
                if (end >= 0) { i = end + 1; continue; }
            }
            sb.Append(text[i]);
            i++;
        }
        return sb.ToString();
    }

    private const int MaxRequestBodyBytes = 1024 * 1024; // 1 MB limit

    internal static bool TryReadRequestBody(HttpListenerRequest request, HttpListenerResponse response, out string body)
    {
        body = string.Empty;
        if (request.ContentLength64 > MaxRequestBodyBytes)
        {
            SendError(response, 413, "Request body exceeds 1 MB limit");
            return false;
        }

        try
        {
            using var ms = new MemoryStream();
            var buffer = new byte[8192];
            int totalRead = 0;
            int bytesRead;
            while ((bytesRead = request.InputStream.Read(buffer, 0, buffer.Length)) > 0)
            {
                totalRead += bytesRead;
                if (totalRead > MaxRequestBodyBytes)
                {
                    SendError(response, 413, "Request body exceeds 1 MB limit");
                    return false;
                }
                ms.Write(buffer, 0, bytesRead);
            }
            body = (request.ContentEncoding ?? Encoding.UTF8).GetString(ms.ToArray());
            return true;
        }
        catch (Exception ex)
        {
            SendError(response, 400, $"Failed to read request body: {ex.Message}");
            return false;
        }
    }

    internal static bool TryGetString(this JsonElement elem, out string? value)
    {
        value = null;
        if (elem.ValueKind == JsonValueKind.String)
        {
            value = elem.GetString();
            return true;
        }
        return false;
    }

    internal static bool TryGetInt32Safe(this JsonElement elem, out int value)
    {
        value = 0;
        if (elem.ValueKind == JsonValueKind.Number)
        {
            return elem.TryGetInt32(out value);
        }
        if (elem.ValueKind == JsonValueKind.String && int.TryParse(elem.GetString(), out value))
        {
            return true;
        }
        return false;
    }

    internal static void SendJson(HttpListenerResponse response, object data)
    {
        try
        {
            string json = JsonSerializer.Serialize(data, _jsonOptions);
            byte[] buffer = Encoding.UTF8.GetBytes(json);
            response.ContentType = "application/json; charset=utf-8";
            response.ContentLength64 = buffer.Length;
            response.OutputStream.Write(buffer, 0, buffer.Length);
        }
        finally
        {
            try { response.Close(); } catch { }
        }
    }

    internal static void SendText(HttpListenerResponse response, string text, string contentType = "text/plain")
    {
        try
        {
            byte[] buffer = Encoding.UTF8.GetBytes(text);
            response.ContentType = $"{contentType}; charset=utf-8";
            response.ContentLength64 = buffer.Length;
            response.OutputStream.Write(buffer, 0, buffer.Length);
        }
        finally
        {
            try { response.Close(); } catch { }
        }
    }

    internal static void SendError(HttpListenerResponse response, int statusCode, string message)
    {
        response.StatusCode = statusCode;
        SendJson(response, new Dictionary<string, object?> { ["error"] = message });
    }

    private static Dictionary<string, object?> Error(string message)
    {
        return new Dictionary<string, object?> { ["status"] = "error", ["error"] = message };
    }

    private static object? GetInstanceFieldValue(object source, string fieldName)
    {
        const System.Reflection.BindingFlags Flags =
            System.Reflection.BindingFlags.Instance |
            System.Reflection.BindingFlags.Public |
            System.Reflection.BindingFlags.NonPublic |
            System.Reflection.BindingFlags.DeclaredOnly;

        for (var type = source.GetType(); type != null; type = type.BaseType)
        {
            var field = type.GetField(fieldName, Flags);
            if (field != null)
                return field.GetValue(source);
        }

        return null;
    }

    private static void AddMenuOptionIfVisible(
        List<Dictionary<string, object?>> options,
        object owner,
        string fieldName,
        string label)
    {
        try
        {
            var btn = GetInstanceFieldValue(owner, fieldName);
            if (btn is Control ctrl && IsNodeVisible(ctrl))
            {
                var isEnabled = btn.GetType().GetProperty("IsEnabled")?.GetValue(btn) as bool?;
                options.Add(new Dictionary<string, object?>
                {
                    ["name"] = label,
                    ["enabled"] = isEnabled ?? true
                });
            }
        }
        catch { }
    }

    internal static List<T> FindAll<T>(Node start) where T : Node
    {
        var list = new List<T>();
        if (IsLiveNode(start))
            FindAllRecursive(start, list);
        return list;
    }

    internal static string GetGameBuildId()
    {
        try
        {
            var version = MegaCrit.Sts2.Core.Nodes.NGame.GetGameVersion();
            if (!string.IsNullOrWhiteSpace(version))
                return version;
        }
        catch { }

        try
        {
            var asm = typeof(MegaCrit.Sts2.Core.Runs.RunManager).Assembly;
            var ver = asm.GetName().Version;
            if (ver != null)
                return $"v{ver.Major}.{ver.Minor}.{ver.Build}";
        }
        catch { }

        return "v0.113.1";
    }

    internal static List<NEventOptionButton> GetValidEventOptionButtons(NEventRoom uiRoom)
    {
        return FindAll<NEventOptionButton>(uiRoom)
            .Where(b => IsLiveNode(b) && b.Option != null)
            .ToList();
    }

    internal static List<NCardHolder> GetValidCardRewardHolders(NCardRewardSelectionScreen screen)
    {
        return FindAllSortedByPosition<NCardHolder>(screen)
            .Where(h => IsLiveNode(h) && h.CardModel != null)
            .ToList();
    }

    internal static List<NRelicBasicHolder> GetValidRelicSelectionHolders(NChooseARelicSelection screen)
    {
        return FindAll<NRelicBasicHolder>(screen)
            .Where(h => IsLiveNode(h) && h.Relic?.Model != null)
            .ToList();
    }

    internal static List<NTreasureRoomRelicHolder> GetValidTreasureRelicHolders(NTreasureRoomRelicCollection collection)
    {
        return FindAll<NTreasureRoomRelicHolder>(collection)
            .Where(h => IsLiveNode(h) && h.IsEnabled && h.Visible && h.Relic?.Model != null)
            .ToList();
    }

    internal static List<NHandCardHolder> GetValidHandActiveHolders(NPlayerHand hand)
    {
        return hand.ActiveHolders
            .Where(h => IsLiveNode(h) && h.CardModel != null)
            .ToList();
    }

    internal static List<MerchantEntry> GetValidMerchantEntries(MerchantInventory inventory, bool isFakeMerchant = false)
    {
        var list = new List<MerchantEntry>();
        if (inventory == null)
            return list;

        if (isFakeMerchant)
        {
            if (inventory.RelicEntries != null)
            {
                foreach (var entry in inventory.RelicEntries)
                {
                    if (entry != null)
                        list.Add(entry);
                }
            }
            return list;
        }

        if (inventory.CardEntries != null)
        {
            foreach (var entry in inventory.CardEntries)
            {
                if (entry != null)
                    list.Add(entry);
            }
        }
        if (inventory.RelicEntries != null)
        {
            foreach (var entry in inventory.RelicEntries)
            {
                if (entry != null)
                    list.Add(entry);
            }
        }
        if (inventory.PotionEntries != null)
        {
            foreach (var entry in inventory.PotionEntries)
            {
                if (entry != null)
                    list.Add(entry);
            }
        }
        if (inventory.CardRemovalEntry != null)
        {
            list.Add(inventory.CardRemovalEntry);
        }

        return list;
    }

    internal static List<NGridCardHolder> GetValidChooseCardHolders(NChooseACardSelectionScreen screen)
    {
        return FindAllSortedByPosition<NGridCardHolder>(screen)
            .Where(h => IsLiveNode(h) && h.CardModel != null)
            .ToList();
    }

    internal static List<NRewardButton> GetValidRewardButtons(NRewardsScreen screen)
    {
        return FindAll<NRewardButton>(screen)
            .Where(b => IsLiveNode(b) && b.IsEnabled && b.Reward != null)
            .ToList();
    }

    internal static bool TryApplySeed(StartRunLobby? lobby, string? seed)
    {
        if (string.IsNullOrWhiteSpace(seed) || lobby == null)
            return false;
        try
        {
            lobby.SetSeed(seed.Trim());
            return true;
        }
        catch (Exception ex)
        {
            GD.PrintErr($"[STS2 MCP] Failed to apply seed '{seed}': {ex.Message}");
            return false;
        }
    }

    internal static void ObserveTask(System.Threading.Tasks.Task task, string context)
    {
        task.ContinueWith(t =>
        {
            if (t.IsFaulted && t.Exception != null)
            {
                GD.PrintErr($"[STS2 MCP] Async failure in {context}: {t.Exception.GetBaseException().Message}");
            }
        }, System.Threading.Tasks.TaskContinuationOptions.OnlyOnFaulted);
    }

    /// <summary>
    /// FindAll variant that sorts results by visual position (row-major: top-to-bottom, left-to-right).
    /// NGridCardHolder.OnFocus() calls MoveToFront() which scrambles child order for z-rendering.
    /// Sorting by GlobalPosition restores the correct visual order for both single-row (card rewards,
    /// choose-a-card) and multi-row (deck selection grids) layouts.
    /// Uses a transitive two-pass row clustering algorithm with 12f Y tolerance to avoid inconsistent
    /// comparator exceptions while keeping cards on the same horizontal row grouped correctly.
    /// </summary>
    internal static List<T> FindAllSortedByPosition<T>(Node start) where T : Control
    {
        var list = FindAll<T>(start);
        if (list.Count <= 1)
            return list;

        // Step 1: Strict initial sort by Y ascending, then X ascending
        list.Sort((a, b) =>
        {
            int cmpY = a.GlobalPosition.Y.CompareTo(b.GlobalPosition.Y);
            return cmpY != 0 ? cmpY : a.GlobalPosition.X.CompareTo(b.GlobalPosition.X);
        });

        // Step 2: Strict row clustering by anchor Y
        var result = new List<T>(list.Count);
        int i = 0;
        while (i < list.Count)
        {
            float anchorY = list[i].GlobalPosition.Y;
            int j = i + 1;
            while (j < list.Count && Math.Abs(list[j].GlobalPosition.Y - anchorY) <= 12f)
            {
                j++;
            }

            int rowCount = j - i;
            if (rowCount == 1)
            {
                result.Add(list[i]);
            }
            else
            {
                var row = list.GetRange(i, rowCount);
                row.Sort((a, b) => a.GlobalPosition.X.CompareTo(b.GlobalPosition.X));
                result.AddRange(row);
            }
            i = j;
        }

        return result;
    }

    private static void FindAllRecursive<T>(Node node, List<T> found) where T : Node
    {
        if (!IsLiveNode(node))
            return;
        if (node is T item)
            found.Add(item);
        try
        {
            foreach (var child in node.GetChildren())
                FindAllRecursive(child, found);
        }
        catch (ObjectDisposedException) { }
    }

    private static List<Dictionary<string, object?>> BuildHoverTips(IEnumerable<IHoverTip> tips)
    {
        var result = new List<Dictionary<string, object?>>();
        try
        {
            var seen = new HashSet<string>();
            foreach (var tip in IHoverTip.RemoveDupes(tips))
            {
                try
                {
                    string? title = null;
                    string? description = null;

                    if (tip is HoverTip ht)
                    {
                        title = ht.Title != null ? StripRichTextTags(ht.Title) : null;
                        description = StripRichTextTags(ht.Description);
                    }
                    else if (tip is CardHoverTip cardTip)
                    {
                        title = SafeGetText(() => cardTip.Card.Title);
                        description = SafeGetCardDescription(cardTip.Card);
                    }

                    if (title == null && description == null) continue;

                    string key = title ?? description!;
                    if (!seen.Add(key)) continue;

                    result.Add(new Dictionary<string, object?>
                    {
                        ["name"] = title,
                        ["description"] = description
                    });
                }
                catch { /* skip individual tip on error */ }
            }
        }
        catch { /* return partial results */ }
        return result;
    }

    internal static T? FindFirst<T>(Node start) where T : Node
    {
        if (!IsLiveNode(start))
            return null;
        if (start is T result)
            return result;
        Godot.Collections.Array<Node> children;
        try
        {
            children = start.GetChildren();
        }
        catch (ObjectDisposedException)
        {
            return null;
        }

        foreach (var child in children)
        {
            var val = FindFirst<T>(child);
            if (val != null) return val;
        }
        return null;
    }

    internal static bool IsLiveNode(Node? node)
    {
        try
        {
            return node != null && GodotObject.IsInstanceValid(node) && !node.IsQueuedForDeletion();
        }
        catch (ObjectDisposedException)
        {
            return false;
        }
    }

    internal static bool IsNodeVisible(CanvasItem? node)
    {
        try
        {
            return node != null && IsLiveNode(node) && node.Visible && node.IsVisibleInTree();
        }
        catch (ObjectDisposedException)
        {
            return false;
        }
    }

    private static bool IsMapScreenOpenOrVisible()
    {
        var mapScreen = NMapScreen.Instance;
        return mapScreen != null && (mapScreen.IsOpen || IsNodeVisible(mapScreen));
    }

    private static bool IsControlVisibleInTree(NClickableControl? control)
    {
        try
        {
            return control != null &&
                   IsLiveNode(control) &&
                   IsNodeVisible(control);
        }
        catch (ObjectDisposedException)
        {
            return false;
        }
    }

    private static Node? GetOpenModalNode()
    {
        try
        {
            return NModalContainer.Instance?.OpenModal as Node;
        }
        catch (ObjectDisposedException)
        {
            return null;
        }
    }

    private static bool IsDescendantOf(Node? node, Node ancestor)
    {
        try
        {
            for (var current = node; current != null && IsLiveNode(current); current = current.GetParent())
            {
                if (ReferenceEquals(current, ancestor))
                    return true;
            }
        }
        catch (ObjectDisposedException) { }

        return false;
    }

    private static bool IsControlVisibleInOpenModal(NClickableControl? control, Node? openModal = null)
    {
        openModal ??= GetOpenModalNode();
        if (control == null || openModal == null || !IsLiveNode(control) || !IsLiveNode(openModal))
            return false;

        try
        {
            return control.Visible && IsDescendantOf(control, openModal);
        }
        catch (ObjectDisposedException)
        {
            return false;
        }
    }

    private static bool IsPopupButtonActionable(NClickableControl? control)
    {
        if (control == null || !IsLiveNode(control))
            return false;

        try
        {
            return control.IsEnabled &&
                   (IsControlVisibleInTree(control) || IsControlVisibleInOpenModal(control));
        }
        catch (ObjectDisposedException)
        {
            return false;
        }
    }

    private static bool IsControlVisibleOrActionable(NClickableControl? control)
    {
        return IsControlVisibleInTree(control) && control!.IsEnabled;
    }

    private static bool IsFtueNodeActive(Node node)
    {
        if (node is not CanvasItem canvas || !IsLiveNode(node))
            return false;

        if (IsNodeVisible(canvas))
            return true;

        if (ReferenceEquals(GetOpenModalNode(), node))
            return true;

        try
        {
            return GetInstanceFieldValue(node, "_confirmButton") is NClickableControl confirmButton &&
                   (IsControlVisibleInTree(confirmButton) || IsControlVisibleInOpenModal(confirmButton));
        }
        catch (ObjectDisposedException)
        {
            return false;
        }
    }

    private static Dictionary<string, object?>? BuildVisibleFtueState(Node root)
    {
        var tutorialFtue = FindVisibleAcceptTutorialsFtue(root);
        if (tutorialFtue != null && IsFtueNodeActive(tutorialFtue))
        {
            return new Dictionary<string, object?>
            {
                ["state_type"] = "menu",
                ["menu_screen"] = "tutorial_prompt",
                ["message"] = "Enable Tutorials? Choose yes or no.",
                ["options"] = new List<Dictionary<string, object?>>
                {
                    new() { ["name"] = "no", ["enabled"] = true },
                    new() { ["name"] = "yes", ["enabled"] = true }
                }
            };
        }

        var ftue = FindVisibleGenericFtue(root);
        if (ftue != null)
        {
            var canAdvance = FindFtueAdvanceButton(ftue) != null;
            return new Dictionary<string, object?>
            {
                ["state_type"] = "menu",
                ["menu_screen"] = "tutorial",
                ["message"] = "Tutorial popup active. Use advance to dismiss.",
                ["options"] = new List<Dictionary<string, object?>>
                {
                    new() { ["name"] = "advance", ["enabled"] = canAdvance },
                    new() { ["name"] = "proceed", ["enabled"] = canAdvance }
                }
            };
        }

        var popup = BuildVisiblePopupState(root);
        if (popup != null)
            return popup;

        return null;
    }

    private static Dictionary<string, object?>? BuildVisiblePopupState(Node root)
    {
        var popup = FindVisibleVerticalPopup(root);
        var options = popup != null
            ? GetPopupOptions(popup)
            : GetVisiblePopupButtonOptions(root);

        var stateOptions = new List<Dictionary<string, object?>>();
        foreach (var option in options)
        {
            stateOptions.Add(new Dictionary<string, object?>
            {
                ["name"] = option.Name,
                ["enabled"] = option.Button.IsEnabled
            });
        }

        if (stateOptions.Count == 0)
            return null;

        return new Dictionary<string, object?>
        {
            ["state_type"] = "menu",
            ["menu_screen"] = "popup",
            ["message"] = popup != null ? GetVerticalPopupText(popup, "TitleLabel") ?? "Popup active." : "Popup active.",
            ["body"] = popup != null ? GetVerticalPopupText(popup, "BodyLabel") : null,
            ["options"] = stateOptions
        };
    }

    private static MegaCrit.Sts2.Core.Nodes.Ftue.NAcceptTutorialsFtue? FindVisibleAcceptTutorialsFtue(Node root)
    {
        var openModal = GetOpenModalNode();
        if (openModal is MegaCrit.Sts2.Core.Nodes.Ftue.NAcceptTutorialsFtue openFtue &&
            IsFtueNodeActive(openFtue))
        {
            return openFtue;
        }

        foreach (var ftue in FindAll<MegaCrit.Sts2.Core.Nodes.Ftue.NAcceptTutorialsFtue>(root))
        {
            if (IsFtueNodeActive(ftue) || ReferenceEquals(openModal, ftue))
                return ftue;
        }
        return null;
    }

    private static bool IsAnyFtueVisible(Node root)
    {
        return BuildVisibleFtueState(root) != null;
    }

    private static NVerticalPopup? FindVisibleVerticalPopup(Node root)
    {
        var openModal = GetOpenModalNode();
        if (openModal is NVerticalPopup openPopup && GetPopupOptions(openPopup).Count > 0)
            return openPopup;

        if (openModal != null)
        {
            foreach (var popup in FindAll<NVerticalPopup>(openModal))
            {
                if (GetPopupOptions(popup).Count > 0)
                    return popup;
            }
        }

        foreach (var popup in FindAll<NVerticalPopup>(root))
        {
            if ((IsNodeVisible(popup) || (openModal != null && IsDescendantOf(popup, openModal))) &&
                GetPopupOptions(popup).Count > 0)
            {
                return popup;
            }
        }
        return null;
    }

    private static List<(string Name, NClickableControl Button)> GetPopupOptions(NVerticalPopup popup)
    {
        var options = new List<(string Name, NClickableControl Button)>();
        AddPopupOption(options, popup.YesButton, "yes");
        AddPopupOption(options, popup.NoButton, "no");
        return options;
    }

    private static List<(string Name, NClickableControl Button)> GetVisiblePopupButtonOptions(Node root)
    {
        var options = new List<(string Name, NClickableControl Button)>();
        var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        var openModal = GetOpenModalNode();
        if (openModal != null)
        {
            foreach (var button in FindAll<NClickableControl>(openModal))
                AddVisiblePopupButtonOption(options, seen, button, null, openModal);
        }

        foreach (var button in FindAll<NPopupYesNoButton>(root))
        {
            AddVisiblePopupButtonOption(options, seen, button, button.IsYes ? "yes" : "no", null);
        }

        foreach (var modal in FindAll<NModalContainer>(root))
        {
            if (!IsNodeVisible(modal))
                continue;

            foreach (var button in FindAll<NClickableControl>(modal))
                AddVisiblePopupButtonOption(options, seen, button, null, null);
        }

        return options;
    }

    private static void AddVisiblePopupButtonOption(
        List<(string Name, NClickableControl Button)> options,
        HashSet<string> seen,
        NClickableControl? button,
        string? fallback,
        Node? openModal)
    {
        if (button == null || !IsLiveNode(button) || !button.IsEnabled)
            return;

        if (!(IsControlVisibleInTree(button) || IsControlVisibleInOpenModal(button, openModal)))
            return;

        var label = button is NPopupYesNoButton popupButton
            ? GetPopupButtonLabel(popupButton)
            : GetClickableControlLabel(button!);
        var name = NormalizeMenuOptionName(label) ?? fallback;
        if (string.IsNullOrWhiteSpace(name) || !seen.Add(name))
            return;

        options.Add((name, button!));
    }

    private static void AddPopupOption(
        List<(string Name, NClickableControl Button)> options,
        NPopupYesNoButton? button,
        string fallback)
    {
        if (!IsPopupButtonActionable(button))
            return;

        var label = GetPopupButtonLabel(button!);
        var name = NormalizeMenuOptionName(label) ?? fallback;
        options.Add((name, button!));
    }

    private static string? GetVerticalPopupText(NVerticalPopup popup, string propertyName)
    {
        var label = popup.GetType().GetProperty(propertyName)?.GetValue(popup);
        return GetNodeText(label);
    }

    private static string? GetPopupButtonLabel(NPopupYesNoButton button)
    {
        var label = GetInstanceFieldValue(button, "_label");
        return GetNodeText(label);
    }

    private static string? GetClickableControlLabel(NClickableControl button)
    {
        foreach (var fieldName in new[] { "_label", "_textLabel", "_title", "_buttonLabel" })
        {
            var label = GetNodeText(GetInstanceFieldValue(button, fieldName));
            if (!string.IsNullOrWhiteSpace(label))
                return label;
        }

        foreach (var propName in new[] { "Text", "Label", "Title" })
        {
            var label = SafeGetText(() => button.GetType().GetProperty(propName)?.GetValue(button));
            if (!string.IsNullOrWhiteSpace(label))
                return label;
        }

        var childText = FindNodeTextRecursive(button);
        if (!string.IsNullOrWhiteSpace(childText))
            return childText;

        var nodeName = button.Name.ToString();
        if (!string.IsNullOrWhiteSpace(nodeName))
            return nodeName.EndsWith("Button", StringComparison.OrdinalIgnoreCase)
                ? nodeName[..^"Button".Length]
                : nodeName;

        return null;
    }

    private static string? FindNodeTextRecursive(Node start)
    {
        if (!IsLiveNode(start))
            return null;

        var text = GetNodeText(start);
        if (!string.IsNullOrWhiteSpace(text))
            return text;

        Godot.Collections.Array<Node> children;
        try
        {
            children = start.GetChildren();
        }
        catch (ObjectDisposedException)
        {
            return null;
        }

        foreach (var child in children)
        {
            text = FindNodeTextRecursive(child);
            if (!string.IsNullOrWhiteSpace(text))
                return text;
        }

        return null;
    }

    private static string? GetNodeText(object? node)
    {
        if (node == null)
            return null;

        foreach (var propName in new[] { "Text", "BbcodeText" })
        {
            var text = SafeGetText(() => node.GetType().GetProperty(propName)?.GetValue(node));
            if (!string.IsNullOrWhiteSpace(text))
                return text;
        }

        return null;
    }

    private static string? NormalizeMenuOptionName(string? text)
    {
        if (string.IsNullOrWhiteSpace(text))
            return null;

        var sb = new StringBuilder();
        foreach (var ch in StripRichTextTags(text).Trim().ToLowerInvariant())
        {
            if (char.IsLetterOrDigit(ch))
                sb.Append(ch);
            else if (sb.Length > 0 && sb[^1] != '_')
                sb.Append('_');
        }

        var normalized = sb.ToString().Trim('_');
        return normalized.Length == 0 ? null : normalized;
    }

    private static Node? FindVisibleGenericFtue(Node start)
    {
        if (ReferenceEquals(start, (Godot.Engine.GetMainLoop() as SceneTree)?.Root))
        {
            var openModal = GetOpenModalNode();
            if (openModal != null)
            {
                var openFtue = FindVisibleGenericFtue(openModal);
                if (openFtue != null)
                    return openFtue;
            }
        }

        if (!IsLiveNode(start))
            return null;

        var typeName = start.GetType().FullName ?? "";
        if (typeName.StartsWith("MegaCrit.Sts2.Core.Nodes.Ftue.", StringComparison.Ordinal) &&
            !typeName.EndsWith(".NAcceptTutorialsFtue", StringComparison.Ordinal) &&
            IsFtueNodeActive(start))
        {
            return start;
        }

        Godot.Collections.Array<Node> children;
        try
        {
            children = start.GetChildren();
        }
        catch (ObjectDisposedException)
        {
            return null;
        }

        foreach (var child in children)
        {
            var val = FindVisibleGenericFtue(child);
            if (val != null)
                return val;
        }

        return null;
    }

    private static NClickableControl? FindFtueAdvanceButton(Node ftue)
    {
        foreach (var fieldName in new[]
        {
            "_confirmButton",
            "_advanceButton",
            "_nextButton",
            "_proceedButton",
            "_acknowledgeButton",
            "_arrowButton",
            "_rightArrowButton",
            "_rightButton"
        })
        {
            if (GetInstanceFieldValue(ftue, fieldName) is NClickableControl fieldButton &&
                IsPopupButtonActionable(fieldButton))
            {
                return fieldButton;
            }
        }

        try
        {
            foreach (var field in ftue.GetType().GetFields(
                         System.Reflection.BindingFlags.Public |
                         System.Reflection.BindingFlags.NonPublic |
                         System.Reflection.BindingFlags.Instance))
            {
                if (field.GetValue(ftue) is NClickableControl fieldButton &&
                    IsPopupButtonActionable(fieldButton))
                {
                    return fieldButton;
                }
            }
        }
        catch (ObjectDisposedException)
        {
            return null;
        }

        foreach (var button in FindAll<NClickableControl>(ftue))
        {
            if (IsPopupButtonActionable(button))
                return button;
        }

        return null;
    }

    private static List<CardModel> GetCardGridSelectionCards(NCardGridSelectionScreen screen, out NCardGrid? grid)
    {
        grid = FindFirst<NCardGrid>(screen) ?? GetInstanceFieldValue(screen, "_grid") as NCardGrid;
        var cards = new List<CardModel>();
        if (grid?.SortedCards != null && grid.SortedCards.Count > 0)
        {
            foreach (var card in grid.SortedCards)
            {
                if (card != null)
                    cards.Add(card);
            }
            if (cards.Count > 0)
                return cards;
        }

        if (GetInstanceFieldValue(screen, "_cards") is IEnumerable<CardModel> rawCards)
        {
            foreach (var card in rawCards)
            {
                if (card != null)
                    cards.Add(card);
            }
            if (cards.Count > 0)
                return cards;
        }

        foreach (var holder in FindAllSortedByPosition<NGridCardHolder>(screen))
        {
            if (holder.CardModel != null)
                cards.Add(holder.CardModel);
        }
        return cards;
    }

    private static bool InvokeCardGridSelectionClick(NCardGridSelectionScreen screen, NCardGrid? grid, CardModel targetCard)
    {
        if (grid != null)
        {
            var visibleHolder = grid.GetCardHolder(targetCard);
            if (visibleHolder != null)
            {
                grid.EmitSignal(NCardGrid.SignalName.HolderPressed, visibleHolder);
                return true;
            }
        }

        var onCardClicked = typeof(NCardGridSelectionScreen).GetMethod(
            "OnCardClicked",
            System.Reflection.BindingFlags.Instance |
            System.Reflection.BindingFlags.Public |
            System.Reflection.BindingFlags.NonPublic);
        if (onCardClicked != null)
        {
            onCardClicked.Invoke(screen, new object[] { targetCard });
            return true;
        }
        return false;
    }
}
