using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;
using MegaCrit.Sts2.Core.Nodes.Cards;
using MegaCrit.Sts2.Core.Nodes.Cards.Holders;
using MegaCrit.Sts2.Core.Nodes.CommonUi;
using MegaCrit.Sts2.Core.Nodes.Rewards;
using MegaCrit.Sts2.Core.Nodes.Screens;
using MegaCrit.Sts2.Core.Nodes.Screens.CardSelection;
using MegaCrit.Sts2.Core.Nodes.Screens.Map;
using MegaCrit.Sts2.Core.Nodes.Relics;
using MegaCrit.Sts2.Core.Nodes.Screens.Overlays;
using MegaCrit.Sts2.Core.Nodes.Screens.TreasureRoomRelic;
using MegaCrit.Sts2.Core.Nodes.Screens.Settings;
using MegaCrit.Sts2.Core.Entities.Merchant;
using MegaCrit.Sts2.Core.Models.Events;
using MegaCrit.Sts2.Core.Nodes.Events;
using MegaCrit.Sts2.Core.Nodes.Events.Custom;
using MegaCrit.Sts2.Core.Nodes.Events.Custom.CrystalSphere;
using MegaCrit.Sts2.Core.Nodes.Screens.Shops;
using MegaCrit.Sts2.Core.Nodes.GodotExtensions;
using MegaCrit.Sts2.Core.Map;
using MegaCrit.Sts2.Core.Rooms;
using MegaCrit.Sts2.Core.Nodes.RestSite;
using MegaCrit.Sts2.Core.Nodes.Combat;
using MegaCrit.Sts2.Core.Nodes.Rooms;
using MegaCrit.Sts2.Core.Rewards;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Commands;
using MegaCrit.Sts2.Core.Context;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Entities.Creatures;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Entities.Potions;
using MegaCrit.Sts2.Core.GameActions;
using MegaCrit.Sts2.Core.Runs;
using MegaCrit.Sts2.Core.Nodes.Screens.CharacterSelect;
using MegaCrit.Sts2.Core.Nodes.Screens.MainMenu;
using MegaCrit.Sts2.Core.Nodes.Screens.GameOverScreen;
using MegaCrit.Sts2.Core.Nodes.Screens.Timeline;
using MegaCrit.Sts2.Core.Nodes.Screens.ProfileScreen;
using MegaCrit.Sts2.Core.Nodes.Screens.DailyRun;
using MegaCrit.Sts2.Core.Nodes.Screens.CustomRun;
using MegaCrit.Sts2.Core.Nodes.Screens.Blitz;
using MegaCrit.Sts2.Core.Nodes.Screens.Dread;
using MegaCrit.Sts2.Core.Multiplayer.Game.Lobby;
using Godot;

namespace STS2_MCP;

public static partial class McpMod
{
    private static Dictionary<string, object?> ExecuteAction(string action, Dictionary<string, JsonElement> data)
    {
        if (IsMultiplayerRun())
            return Error("Multiplayer run is active. Use /api/v1/multiplayer instead.");

        if (!RunManager.Instance.IsInProgress)
            return Error("No run in progress");

        var runState = RunManager.Instance?.DebugOnlyGetState();
        if (runState == null)
            return Error("Run state is not available");
        var player = LocalContext.GetMe(runState);
        if (player == null)
            return Error("Could not find local player");

        var tree = (Godot.Engine.GetMainLoop()) as SceneTree;
        if (tree?.Root != null && IsAnyFtueVisible(tree.Root))
            return Error("Blocking popup active. Use menu_select with one of the advertised popup options before gameplay actions.");

        return action switch
        {
            "play_card" => ExecutePlayCard(player, data),
            "use_potion" => ExecuteUsePotion(player, data),
            "discard_potion" => ExecuteDiscardPotion(player, data),
            "end_turn" => ExecuteEndTurn(player),
            "choose_map_node" => ExecuteChooseMapNode(data),
            "choose_event_option" => ExecuteChooseEventOption(data),
            "advance_dialogue" => ExecuteAdvanceDialogue(),
            "choose_rest_option" => ExecuteChooseRestOption(data),
            "shop_purchase" => ExecuteShopPurchase(player, data),
            "claim_reward" => ExecuteClaimReward(data),
            "select_card_reward" => ExecuteSelectCardReward(data),
            "skip_card_reward" => ExecuteSkipCardReward(data),
            "reroll_card_reward" => ExecuteSkipCardReward(data, "REROLL"),
            "sacrifice_card_reward" => ExecuteSkipCardReward(data, "SACRIFICE"),
            "proceed" => ExecuteProceed(),
            "select_card" => ExecuteSelectCard(data),
            "confirm_selection" => ExecuteConfirmSelection(),
            "cancel_selection" => ExecuteCancelSelection(),
            "select_bundle" => ExecuteSelectBundle(data),
            "confirm_bundle_selection" => ExecuteConfirmBundleSelection(),
            "cancel_bundle_selection" => ExecuteCancelBundleSelection(),
            "combat_select_card" => ExecuteCombatSelectCard(data),
            "combat_confirm_selection" => ExecuteCombatConfirmSelection(),
            "select_relic" => ExecuteSelectRelic(data),
            "skip_relic_selection" => ExecuteSkipRelicSelection(),
            "claim_treasure_relic" => ExecuteClaimTreasureRelic(data),
            "crystal_sphere_set_tool" => ExecuteCrystalSphereSetTool(data),
            "crystal_sphere_click_cell" => ExecuteCrystalSphereClickCell(data),
            "crystal_sphere_proceed" => ExecuteCrystalSphereProceed(),
            _ => Error($"Unknown action: {action}")
        };
    }

    private static Dictionary<string, object?> ExecutePlayCard(Player player, Dictionary<string, JsonElement> data)
    {
        if (!CombatManager.Instance.IsInProgress)
            return Error("Not in combat");
        if (!IsPlayPhase(player))
            return Error("Not in play phase - cannot act during enemy turn");
        if (CombatManager.Instance.PlayerActionsDisabled)
            return Error("Player actions are currently disabled");
        if (!player.Creature.IsAlive)
            return Error("Player creature is dead - cannot play cards");

        var combatState = player.Creature.CombatState;
        if (combatState == null)
            return Error("No combat state");

        // Get card by index in hand
        if (!data.TryGetValue("card_index", out var indexElem) || !indexElem.TryGetInt32Safe(out int cardIndex))
            return Error("Missing or invalid 'card_index': must be an integer");

        var hand = player.PlayerCombatState?.Hand;
        if (hand == null)
            return Error("No hand available");

        if (cardIndex < 0 || cardIndex >= hand.Cards.Count)
            return Error($"card_index {cardIndex} out of range (hand has {hand.Cards.Count} cards)");

        var card = hand.Cards[cardIndex];

        if (!card.CanPlay(out var reason, out _))
            return Error($"Card '{card.Title}' cannot be played: {reason}");

        // Resolve target
        Creature? target = null;
        if (card.TargetType == TargetType.AnyEnemy)
        {
            if (!data.TryGetValue("target", out var targetElem))
                return Error("Card requires a target. Provide 'target' with an entity_id.");

            string targetId = targetElem.TryGetString(out var tid) ? tid ?? "" : targetElem.ToString();
            target = ResolveTarget(combatState, targetId);
            if (target == null)
                return Error($"Target '{targetId}' not found among alive enemies");
        }
        else if (card.TargetType == TargetType.AnyAlly || card.TargetType == TargetType.AnyPlayer)
        {
            if (data.TryGetValue("target", out var targetElem))
            {
                string targetId = targetElem.TryGetString(out var tid) ? tid ?? "" : targetElem.ToString();
                target = ResolveAllyTarget(combatState, player.RunState, targetId);
                if (target == null)
                    return Error($"Target '{targetId}' not found among alive allies");
            }
            else
            {
                target = player.Creature;
            }
        }

        // Play the card via the action queue (same path as the game UI)
        RunManager.Instance.ActionQueueSynchronizer.RequestEnqueue(new PlayCardAction(card, target));

        return new Dictionary<string, object?>
        {
            ["status"] = "ok",
            ["message"] = $"Playing '{card.Title}'" + (target != null ? $" targeting {SafeGetText(() => target.Monster?.Title) ?? "target"}" : "")
        };
    }

    private static Dictionary<string, object?> ExecuteEndTurn(Player player)
    {
        if (!CombatManager.Instance.IsInProgress)
            return Error("Not in combat");
        if (!IsPlayPhase(player))
            return Error("Not in play phase - cannot act during enemy turn");
        if (CombatManager.Instance.PlayerActionsDisabled)
            return Error("Player actions are currently disabled (turn may already be ending)");

        // Match the game's own CanTurnBeEnded guard (NEndTurnButton.cs:114-123)
        var hand = NCombatRoom.Instance?.Ui?.Hand;
        if (hand != null && (hand.InCardPlay || hand.CurrentMode != NPlayerHand.Mode.Play))
            return Error("Cannot end turn while a card is being played or hand is in selection mode");

        PlayerCmd.EndTurn(player, canBackOut: false);

        return new Dictionary<string, object?>
        {
            ["status"] = "ok",
            ["message"] = "Ending turn"
        };
    }

    private static Dictionary<string, object?> ExecuteUsePotion(Player player, Dictionary<string, JsonElement> data)
    {
        if (!data.TryGetValue("slot", out var slotElem) || !slotElem.TryGetInt32Safe(out int slot))
            return Error("Missing or invalid 'slot' (potion slot index must be an integer)");

        if (slot < 0 || slot >= player.PotionSlots.Count)
            return Error($"Potion slot {slot} out of range (player has {player.PotionSlots.Count} slots)");

        var potion = player.GetPotionAtSlotIndex(slot);
        if (potion == null)
            return Error($"No potion in slot {slot}");
        if (potion.IsQueued)
            return Error($"Potion '{SafeGetText(() => potion.Title)}' is already queued for use");
        if (potion.Owner.Creature.IsDead)
            return Error("Cannot use potion - player creature is dead");
        bool inCombat = CombatManager.Instance.IsInProgress;
        if (!inCombat && string.Equals(potion.Id.Entry, "FOUL_POTION", System.StringComparison.OrdinalIgnoreCase))
        {
            if (player.RunState.CurrentRoom is MerchantRoom && NMerchantRoom.Instance?.Inventory is { IsOpen: true } merchInv)
            {
                var closeErr = TryCloseMerchantInventory(merchInv);
                if (closeErr != null)
                    return Error($"Cannot use Foul Potion while shop inventory is open ({closeErr})");
            }
            else if (player.RunState.CurrentRoom is EventRoom evtRoom
                     && evtRoom.CanonicalEvent is FakeMerchant
                     && NEventRoom.Instance is { } uiRoom)
            {
                var fmNode = FindFirst<NFakeMerchant>(uiRoom);
                var fmInv = fmNode != null ? FindFirst<NMerchantInventory>(fmNode) : null;
                if (fmInv is { IsOpen: true })
                {
                    var closeErr = TryCloseMerchantInventory(fmInv);
                    if (closeErr != null)
                        return Error($"Cannot use Foul Potion while fake merchant inventory is open ({closeErr})");
                }
            }
        }
        if (!potion.PassesCustomUsabilityCheck)
            return Error($"Potion '{SafeGetText(() => potion.Title)}' cannot be used right now");

        // inCombat resolved above
        if (potion.Usage == PotionUsage.CombatOnly)
        {
            if (!inCombat)
                return Error($"Potion '{SafeGetText(() => potion.Title)}' can only be used in combat");
            if (!IsPlayPhase(player))
                return Error("Cannot use potions outside of play phase");
        }
        else if (potion.Usage == PotionUsage.Automatic)
            return Error($"Potion '{SafeGetText(() => potion.Title)}' is automatic and cannot be manually used");

        if (inCombat && CombatManager.Instance.PlayerActionsDisabled)
            return Error("Player actions are currently disabled");

        // Resolve target
        Creature? target = null;
        var combatState = player.Creature.CombatState;

        switch (potion.TargetType)
        {
            case TargetType.AnyEnemy:
                if (!data.TryGetValue("target", out var targetElem))
                    return Error("Potion requires a target enemy. Provide 'target' with an entity_id.");
                string targetId = targetElem.TryGetString(out var tid) ? tid ?? "" : targetElem.ToString();
                if (combatState == null)
                    return Error("No combat state for target resolution");
                target = ResolveTarget(combatState, targetId);
                if (target == null)
                    return Error($"Target '{targetId}' not found among alive enemies");
                break;
            case TargetType.Self:
                target = player.Creature;
                break;
            case TargetType.AnyAlly:
            case TargetType.AnyPlayer:
                if (data.TryGetValue("target", out var allyTargetElem))
                {
                    string allyId = allyTargetElem.TryGetString(out var atid) ? atid ?? "" : allyTargetElem.ToString();
                    if (!string.IsNullOrWhiteSpace(allyId))
                    {
                        target = ResolveAllyTarget(combatState, player.RunState, allyId);
                        if (target == null)
                            return Error($"Ally target '{allyId}' not found among alive allies/players");
                    }
                    else
                    {
                        target = player.Creature;
                    }
                }
                else
                {
                    target = player.Creature;
                }
                break;
            default:
                target = null;
                break;
        }

        potion.EnqueueManualUse(target);

        string targetMsg = potion.TargetType switch
        {
            TargetType.AnyEnemy => $" targeting {SafeGetText(() => target?.Monster?.Title) ?? "enemy"}",
            TargetType.Self => " on self",
            TargetType.AnyPlayer or TargetType.AnyAlly => target == player.Creature ? " on self" : $" targeting {SafeGetText(() => target?.Name) ?? "ally"}",
            _ => ""
        };

        return new Dictionary<string, object?>
        {
            ["status"] = "ok",
            ["message"] = $"Using potion '{SafeGetText(() => potion.Title)}' from slot {slot}{targetMsg}"
        };
    }

    private static Dictionary<string, object?> ExecuteDiscardPotion(Player player, Dictionary<string, JsonElement> data)
    {
        if (!data.TryGetValue("slot", out var slotElem) || !slotElem.TryGetInt32Safe(out int slot))
            return Error("Missing or invalid 'slot' (potion slot index must be an integer)");

        if (slot < 0 || slot >= player.PotionSlots.Count)
            return Error($"Potion slot {slot} out of range (player has {player.PotionSlots.Count} slots)");

        var potion = player.GetPotionAtSlotIndex(slot);
        if (potion == null)
            return Error($"No potion in slot {slot}");
        if (potion.IsQueued)
            return Error($"Potion '{SafeGetText(() => potion.Title)}' is already queued for use");
        if (player.Creature.IsDead)
            return Error("Cannot discard potion - player creature is dead");
        if (CombatManager.Instance?.IsInProgress == true && CombatManager.Instance.PlayerActionsDisabled)
            return Error("Player actions are currently disabled");

        string potionName = SafeGetText(() => potion.Title) ?? "unknown";
        ObserveTask(PotionCmd.Discard(potion), "PotionCmd.Discard");

        return new Dictionary<string, object?>
        {
            ["status"] = "ok",
            ["message"] = $"Discarded potion '{potionName}' from slot {slot}"
        };
    }

    private static Dictionary<string, object?> ExecuteChooseEventOption(Dictionary<string, JsonElement> data)
    {
        var uiRoom = NEventRoom.Instance;
        if (uiRoom == null)
            return Error("Event room is not open");

        if (!data.TryGetValue("index", out var indexElem) || !indexElem.TryGetInt32Safe(out int index))
            return Error("Missing or invalid 'index' (event option index must be an integer)");

        var buttons = GetValidEventOptionButtons(uiRoom);

        if (buttons.Count == 0)
            return Error("No event options available");
        if (index < 0 || index >= buttons.Count)
            return Error($"Event option index {index} out of range ({buttons.Count} options)");

        var button = buttons[index];
        if (button.Option.IsLocked)
            return Error($"Event option {index} is locked");
        string title = SafeGetText(() => button.Option.Title) ?? "option";
        button.ForceClick();

        return new Dictionary<string, object?>
        {
            ["status"] = "ok",
            ["message"] = $"Choosing event option: {title}"
        };
    }

    private static Dictionary<string, object?> ExecuteAdvanceDialogue()
    {
        var uiRoom = NEventRoom.Instance;
        if (uiRoom == null)
            return Error("Event room is not open");

        var ancientLayout = FindFirst<NAncientEventLayout>(uiRoom);
        if (ancientLayout == null)
            return Error("No ancient dialogue active");

        var hitbox = ancientLayout.GetNodeOrNull<NClickableControl>("%DialogueHitbox");
        if (hitbox == null || !hitbox.Visible || !hitbox.IsEnabled)
            return Error("Dialogue hitbox not available - dialogue may have ended");

        hitbox.ForceClick();

        return new Dictionary<string, object?>
        {
            ["status"] = "ok",
            ["message"] = "Advancing dialogue"
        };
    }

    private static Dictionary<string, object?> ExecuteChooseRestOption(Dictionary<string, JsonElement> data)
    {
        if (!data.TryGetValue("index", out var indexElem) || !indexElem.TryGetInt32Safe(out int index))
            return Error("Missing or invalid 'index' (rest site option index must be an integer)");

        var restRoom = NRestSiteRoom.Instance;
        if (restRoom == null)
            return Error("Rest site room is not open");

        var roomOptions = restRoom.Options;
        if (roomOptions == null || roomOptions.Count == 0)
            return Error("No rest site options available");
        if (index < 0 || index >= roomOptions.Count)
            return Error($"Rest option index {index} out of range ({roomOptions.Count} options)");

        var targetOption = roomOptions[index];
        if (!targetOption.IsEnabled)
            return Error($"Rest option {index} ({targetOption.OptionId}) is disabled");

        NRestSiteButton? button = null;
        try { button = restRoom.GetButtonForOption(targetOption); }
        catch { }
        if (button == null)
        {
            foreach (var candidate in FindAll<NRestSiteButton>(restRoom))
            {
                if (ReferenceEquals(candidate.Option, targetOption))
                {
                    button = candidate;
                    break;
                }
            }
        }
        if (button == null || !IsLiveNode(button) || !button.IsEnabled)
            return Error($"Rest option {index} ({targetOption.OptionId}) is animating or not clickable yet; retry in a moment");

        string optionName = SafeGetText(() => targetOption.Title) ?? targetOption.OptionId;
        button.ForceClick();

        return new Dictionary<string, object?>
        {
            ["status"] = "ok",
            ["message"] = $"Selecting rest site option: {optionName}"
        };
    }

    private static Dictionary<string, object?> ExecuteShopPurchase(Player player, Dictionary<string, JsonElement> data)
    {
        MerchantInventory? inventory = null;
        bool isRegularMerchant = false;

        if (player.RunState.CurrentRoom is MerchantRoom merchantRoom)
        {
            isRegularMerchant = true;
            // Regular merchant - auto-open inventory if needed
            var merchUI = NMerchantRoom.Instance;
            if (merchUI?.Inventory != null && !merchUI.Inventory.IsOpen)
                merchUI.OpenInventory();
            inventory = ResolveLocalMerchantInventory(merchantRoom);
        }
        else if (player.RunState.CurrentRoom is EventRoom eventRoom
                 && eventRoom.CanonicalEvent is FakeMerchant
                 && (eventRoom.LocalMutableEvent ?? eventRoom.CanonicalEvent) is FakeMerchant fakeMerchant)
        {
            // Fake merchant event - auto-open via button if needed
            if (!fakeMerchant.StartedFight)
            {
                var uiRoom = NEventRoom.Instance;
                if (uiRoom != null)
                {
                    var fmNode = FindFirst<NFakeMerchant>(uiRoom);
                    if (fmNode != null)
                    {
                        var inventoryUI = FindFirst<NMerchantInventory>(fmNode);
                        if (inventoryUI != null && !inventoryUI.IsOpen)
                        {
                            var btn = fmNode.MerchantButton;
                            if (btn != null && btn.Visible && btn.IsEnabled)
                                btn.ForceClick();
                        }
                    }
                }
            }
            inventory = fakeMerchant.Inventory;
        }
        else
        {
            return Error("Not in a shop");
        }

        if (inventory == null)
            return Error("Shop inventory not ready yet; wait a moment and retry");

        if (!data.TryGetValue("index", out var indexElem) || !indexElem.TryGetInt32Safe(out int index))
            return Error("Missing or invalid 'index' (shop item index must be an integer)");

        var validEntries = GetValidMerchantEntries(inventory, isFakeMerchant: !isRegularMerchant);
        if (index < 0 || index >= validEntries.Count)
            return Error($"Shop item index {index} out of range ({validEntries.Count} items)");

        var entry = validEntries[index];
        if (!entry.IsStocked)
            return Error("Item is sold out");
        if (!entry.EnoughGold)
            return Error($"Not enough gold (need {entry.Cost}, have {player.Gold})");

        if (isRegularMerchant && RunManager.Instance?.MerchantSynchronizer != null)
            ObserveTask(RunManager.Instance.MerchantSynchronizer.PurchaseLocalEntry(entry), "PurchaseLocalEntry");
        else
            ObserveTask(entry.OnTryPurchaseUnsynchronized(inventory, false), "OnTryPurchaseUnsynchronized");
        return new Dictionary<string, object?>
        {
            ["status"] = "ok",
            ["message"] = $"Purchasing item for {entry.Cost} gold"
        };
    }

    private static Dictionary<string, object?> ExecuteChooseMapNode(Dictionary<string, JsonElement> data)
    {
        var mapScreen = NMapScreen.Instance;
        if (mapScreen == null || (!mapScreen.IsOpen && !IsNodeVisible(mapScreen)))
            return Error("Map screen is not open");

        if (!data.TryGetValue("index", out var indexElem) || !indexElem.TryGetInt32Safe(out int index))
            return Error("Missing or invalid 'index' (map node index must be an integer)");

        var travelable = FindAll<NMapPoint>(mapScreen)
            .Where(mp => mp.State == MapPointState.Travelable && mp.Point != null)
            .OrderBy(mp => mp.Point!.coord.col)
            .ThenBy(mp => mp.Point!.coord.row)
            .ToList();

        if (travelable.Count == 0)
            return Error("No travelable map nodes available");
        if (index < 0 || index >= travelable.Count)
            return Error($"Map node index {index} out of range ({travelable.Count} options available)");

        var target = travelable[index];
        var pt = target.Point!;
        mapScreen.OnMapPointSelectedLocally(target);

        return new Dictionary<string, object?>
        {
            ["status"] = "ok",
            ["message"] = $"Traveling to {pt.PointType} at ({pt.coord.col},{pt.coord.row})"
        };
    }

    private static Dictionary<string, object?> ExecuteClaimReward(Dictionary<string, JsonElement> data)
    {
        var overlay = NOverlayStack.Instance?.Peek();
        if (overlay is not NRewardsScreen rewardsScreen)
            return Error("Rewards screen is not open");

        if (!data.TryGetValue("index", out var indexElem) || !indexElem.TryGetInt32Safe(out int index))
            return Error("Missing or invalid 'index' (reward index must be an integer)");

        var enabledButtons = GetValidRewardButtons(rewardsScreen);

        if (index < 0 || index >= enabledButtons.Count)
            return Error($"Reward index {index} out of range (screen has {enabledButtons.Count} claimable rewards)");

        var button = enabledButtons[index];
        var reward = button.Reward!;
        string rewardDesc = GetRewardTypeName(reward);
        if (reward is GoldReward g)
            rewardDesc = $"gold ({g.Amount})";
        else if (reward is PotionReward p)
            rewardDesc = $"potion ({SafeGetText(() => p.Potion?.Title)})";
        else if (reward is CardReward)
            rewardDesc = "card (opens card selection)";

        button.ForceClick();

        return new Dictionary<string, object?>
        {
            ["status"] = "ok",
            ["message"] = $"Claiming reward: {rewardDesc}"
        };
    }

    private static Dictionary<string, object?> ExecuteSelectCardReward(Dictionary<string, JsonElement> data)
    {
        var overlay = NOverlayStack.Instance?.Peek();
        if (overlay is not NCardRewardSelectionScreen cardScreen)
            return Error("Card reward selection screen is not open");

        if (!data.TryGetValue("card_index", out var indexElem) || !indexElem.TryGetInt32Safe(out int cardIndex))
            return Error("Missing or invalid 'card_index': must be an integer");

        var cardHolders = GetValidCardRewardHolders(cardScreen);
        if (cardIndex < 0 || cardIndex >= cardHolders.Count)
            return Error($"Card index {cardIndex} out of range (screen has {cardHolders.Count} cards)");

        var holder = cardHolders[cardIndex];
        string cardName = SafeGetText(() => holder.CardModel?.Title) ?? "unknown";
        holder.EmitSignal(NCardHolder.SignalName.Pressed, holder);

        return new Dictionary<string, object?>
        {
            ["status"] = "ok",
            ["message"] = $"Selecting card: {cardName}"
        };
    }

    private static Dictionary<string, object?> ExecuteSkipCardReward(Dictionary<string, JsonElement>? data = null, string? defaultOption = null)
    {
        var overlay = NOverlayStack.Instance?.Peek();
        if (overlay is not NCardRewardSelectionScreen cardScreen)
            return Error("Card reward selection screen is not open");

        var altButtons = FindAll<NCardRewardAlternativeButton>(cardScreen);
        if (altButtons.Count == 0)
            return Error("No skip option available on this card reward");

        var extraOptionsField = typeof(NCardRewardSelectionScreen).GetField(
            "_extraOptions",
            System.Reflection.BindingFlags.Instance | System.Reflection.BindingFlags.NonPublic);
        var extraOptions = extraOptionsField?.GetValue(cardScreen) as System.Collections.IList;

        int targetIdx = 0;
        string? targetOption = defaultOption;
        bool hasExplicitIndex = false;
        if (data != null)
        {
            if (data.TryGetValue("option", out var optElem))
            {
                if (!optElem.TryGetString(out var optStr))
                    return Error("Invalid 'option' (card reward option must be a string)");
                targetOption = optStr;
            }
            else if (data.TryGetValue("index", out var idxElem))
            {
                if (!idxElem.TryGetInt32Safe(out var idxVal))
                    return Error("Invalid 'index' (card reward alternative index must be an integer)");
                targetIdx = idxVal;
                hasExplicitIndex = true;
            }
        }

        if (!string.IsNullOrWhiteSpace(targetOption))
        {
            if (extraOptions == null)
                return Error($"Card reward option '{targetOption}' requested, but alternative options are unavailable");

            bool found = false;
            for (int i = 0; i < altButtons.Count && i < extraOptions.Count; i++)
            {
                if (extraOptions[i] is MegaCrit.Sts2.Core.Entities.CardRewardAlternatives.CardRewardAlternative alt
                    && string.Equals(alt.OptionId, targetOption, System.StringComparison.OrdinalIgnoreCase))
                {
                    targetIdx = i;
                    found = true;
                    break;
                }
            }
            if (!found)
                return Error($"Card reward option '{targetOption}' not found among available alternatives");
        }
        else if (hasExplicitIndex)
        {
            if (targetIdx < 0 || targetIdx >= altButtons.Count)
                return Error($"Card reward alternative index {targetIdx} out of range ({altButtons.Count} alternatives available)");
        }
        else
        {
            targetIdx = 0;
        }

        string chosenOptionId = "Skip";
        if (extraOptions != null && targetIdx < extraOptions.Count && extraOptions[targetIdx] is MegaCrit.Sts2.Core.Entities.CardRewardAlternatives.CardRewardAlternative chosenAlt)
        {
            chosenOptionId = chosenAlt.OptionId ?? chosenOptionId;
        }

        altButtons[targetIdx].ForceClick();

        return new Dictionary<string, object?>
        {
            ["status"] = "ok",
            ["option_id"] = chosenOptionId,
            ["message"] = $"Selected card reward alternative: {chosenOptionId}"
        };
    }

    private static Dictionary<string, object?> ExecuteProceed()
    {
        var runState = RunManager.Instance?.IsInProgress == true ? RunManager.Instance.DebugOnlyGetState() : null;
        if (runState == null)
            return Error("No active run");

        var overlay = NOverlayStack.Instance?.Peek();
        if (overlay != null && overlay is not NRewardsScreen)
            return Error($"Cannot proceed while modal/overlay {overlay.GetType().Name} is open");

        // Try rewards overlay
        if (overlay is NRewardsScreen rewardsScreen)
        {
            var btn = FindFirst<NProceedButton>(rewardsScreen);
            if (btn is { IsEnabled: true })
            {
                btn.ForceClick();
                return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = "Proceeding from rewards" };
            }
            return Error("Rewards screen is open, but Proceed button is not enabled");
        }

        // Try rest site
        if (NRestSiteRoom.Instance is { } restRoom && restRoom.ProceedButton?.IsEnabled == true)
        {
            restRoom.ProceedButton.ForceClick();
            return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = "Proceeding from rest site" };
        }

        // Try merchant - close inventory first if open, then proceed
        if (NMerchantRoom.Instance is { } merchRoom)
        {
            if (merchRoom.Inventory?.IsOpen == true)
            {
                var shopCloseError = TryCloseMerchantInventory(merchRoom.Inventory);
                if (shopCloseError != null)
                    return Error($"Shop inventory is open but could not be closed ({shopCloseError})");
                return new Dictionary<string, object?>
                {
                    ["status"] = "ok",
                    ["message"] = "Closing shop inventory; call proceed again to leave the shop room"
                };
            }
            if (merchRoom.ProceedButton?.IsEnabled == true)
            {
                merchRoom.ProceedButton.ForceClick();
                return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = "Proceeding from shop" };
            }
        }

        // Try fake merchant - close inventory first if open, then proceed
        if (NEventRoom.Instance is { } evtRoom)
        {
            var fmNode = FindFirst<NFakeMerchant>(evtRoom);
            if (fmNode != null)
            {
                var fmInventory = FindFirst<NMerchantInventory>(fmNode);
                if (fmInventory is { IsOpen: true })
                {
                    var fmCloseError = TryCloseMerchantInventory(fmInventory);
                    if (fmCloseError != null)
                        return Error($"Fake merchant inventory is open but could not be closed ({fmCloseError})");
                    return new Dictionary<string, object?>
                    {
                        ["status"] = "ok",
                        ["message"] = "Closing fake merchant inventory; call proceed again to leave the event"
                    };
                }
                var proceedBtn = FindFirst<NProceedButton>(fmNode);
                if (proceedBtn is { IsEnabled: true })
                {
                    proceedBtn.ForceClick();
                    return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = "Proceeding from fake merchant" };
                }
            }
        }

        // Try treasure room
        var treasureUI = FindFirst<NTreasureRoom>(
            ((Godot.SceneTree)Godot.Engine.GetMainLoop()).Root);
        if (treasureUI?.ProceedButton != null && treasureUI.ProceedButton.IsEnabled)
        {
            treasureUI.ProceedButton.ForceClick();
            return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = "Proceeding from treasure room" };
        }

        return Error("No proceed button available or enabled");
    }

    /// <summary>
    /// Close a merchant inventory the same way a player does. Returns null on
    /// success, or a human-readable failure reason.
    /// </summary>
    /// <remarks>
    /// Reflection must target the DECLARING type (typeof(NMerchantInventory)),
    /// not inventory.GetType(): the fake merchant scene instantiates
    /// NFakeMerchantInventory, a scene-script subclass, and Type.GetMethod/
    /// GetField on a derived class does not return private members declared on
    /// the base — which is why "Close() not found via reflection" happened
    /// there while the regular shop worked.
    /// The game closes the inventory through the back button's Released signal,
    /// which is wired to Close() in NMerchantInventory._Ready(); clicking that
    /// button is the most faithful path, with the direct Close() call as a
    /// fallback. Failures surface the real reason instead of a bare false.
    /// </remarks>
    private static string? TryCloseMerchantInventory(NMerchantInventory inventory)
    {
        var declaringType = typeof(NMerchantInventory);
        var backButton = declaringType.GetField(
            "_backButton",
            System.Reflection.BindingFlags.Instance |
            System.Reflection.BindingFlags.NonPublic)?.GetValue(inventory);
        if (backButton is NClickableControl clickable && clickable.IsEnabled && IsNodeVisible(clickable))
        {
            try
            {
                clickable.ForceClick();
                if (!inventory.IsOpen)
                    return null;
            }
            catch (System.Exception ex)
            {
                GD.PrintErr($"[STS2 MCP] Merchant back-button close failed, falling back to Close(): {ex.GetType().Name}: {ex.Message}");
            }
        }

        try
        {
            var closeMethod = declaringType.GetMethod(
                "Close",
                System.Reflection.BindingFlags.Instance |
                System.Reflection.BindingFlags.Public |
                System.Reflection.BindingFlags.NonPublic);
            if (closeMethod == null)
                return "NMerchantInventory.Close() not found via reflection";

            closeMethod.Invoke(inventory, null);
            return null;
        }
        catch (System.Exception ex)
        {
            var root = ex.InnerException ?? ex;
            return $"{root.GetType().Name}: {root.Message}";
        }
    }

    private static Dictionary<string, object?> ExecuteSelectCard(Dictionary<string, JsonElement> data)
    {
        var overlay = NOverlayStack.Instance?.Peek();

        if (!data.TryGetValue("index", out var indexElem) || !indexElem.TryGetInt32Safe(out int index))
            return Error("Missing or invalid 'index' (card index must be an integer)");

        if (overlay is NCardGridSelectionScreen gridScreen)
        {
            // Once a card has opened the preview, the grid is no longer the active
            // interaction surface. Some clients repeat select_card(index) because
            // older state responses only exposed card indices. Treat that repeated
            // selection as confirmation instead of emitting a no-op grid signal.
            foreach (var containerName in new[] { "%UpgradeSinglePreviewContainer", "%UpgradeMultiPreviewContainer", "%PreviewContainer", "%EnchantSinglePreviewContainer", "%EnchantMultiPreviewContainer" })
            {
                if (gridScreen.GetNodeOrNull<Godot.Control>(containerName)?.Visible == true)
                {
                    var confirmResult = ExecuteConfirmSelection();
                    if (confirmResult.TryGetValue("status", out var status) && status?.ToString() == "ok")
                    {
                        confirmResult["message"] =
                            "Card selection preview was already open; confirming the selected card instead of selecting it again";
                    }
                    return confirmResult;
                }
            }

            var gridCards = GetCardGridSelectionCards(gridScreen, out var grid);
            if (index < 0 || index >= gridCards.Count)
                return Error($"Card index {index} out of range ({gridCards.Count} cards available)");

            var targetCard = gridCards[index];
            string cardName = SafeGetText(() => targetCard.Title) ?? "unknown";
            if (!InvokeCardGridSelectionClick(gridScreen, grid, targetCard))
                return Error("Card grid click handler not found in selection screen");

            return new Dictionary<string, object?>
            {
                ["status"] = "ok",
                ["message"] = $"Toggling card selection: {cardName}"
            };
        }
        else if (overlay is NChooseACardSelectionScreen chooseScreen)
        {
            var holders = GetValidChooseCardHolders(chooseScreen);
            if (index < 0 || index >= holders.Count)
                return Error($"Card index {index} out of range ({holders.Count} cards available)");

            var holder = holders[index];
            string cardName = SafeGetText(() => holder.CardModel?.Title) ?? "unknown";
            holder.EmitSignal(NCardHolder.SignalName.Pressed, holder);

            return new Dictionary<string, object?>
            {
                ["status"] = "ok",
                ["message"] = $"Choosing card: {cardName}"
            };
        }

        return Error("No card selection screen is open");
    }

    private static Dictionary<string, object?> ExecuteConfirmSelection()
    {
        var overlay = NOverlayStack.Instance?.Peek();
        if (overlay is NChooseACardSelectionScreen)
            return Error("Choose-a-card screen requires no confirmation - use select_card(index) to pick directly");
        if (overlay is not NCardGridSelectionScreen screen)
            return Error("No card selection screen is open");

        // Check all preview containers (upgrade uses UpgradeSinglePreviewContainer / UpgradeMultiPreviewContainer,
        // NDeckCardSelectScreen uses PreviewContainer with %PreviewConfirm,
        // NDeckEnchantSelectScreen uses EnchantSingle/EnchantMultiPreviewContainer)
        foreach (var containerName in new[] { "%UpgradeSinglePreviewContainer", "%UpgradeMultiPreviewContainer", "%PreviewContainer", "%EnchantSinglePreviewContainer", "%EnchantMultiPreviewContainer" })
        {
            var container = screen.GetNodeOrNull<Godot.Control>(containerName);
            if (container?.Visible == true)
            {
                var confirm = container.GetNodeOrNull<NConfirmButton>("Confirm")
                              ?? container.GetNodeOrNull<NConfirmButton>("%PreviewConfirm");
                if (confirm is { IsEnabled: true })
                {
                    confirm.ForceClick();
                    return new Dictionary<string, object?>
                    {
                        ["status"] = "ok",
                        ["message"] = "Confirming selection from preview"
                    };
                }
            }
        }

        // Try main confirm button
        var mainConfirm = screen.GetNodeOrNull<NConfirmButton>("Confirm")
                          ?? screen.GetNodeOrNull<NConfirmButton>("%Confirm");
        if (mainConfirm is { IsEnabled: true })
        {
            mainConfirm.ForceClick();
            return new Dictionary<string, object?>
            {
                ["status"] = "ok",
                ["message"] = "Confirming selection"
            };
        }

        // Fallback: find ANY enabled NConfirmButton in the screen tree.
        // Covers NCardGridSelectionScreen subclasses (like NDeckEnchantSelectScreen)
        // whose confirm button isn't in any of the known container paths above.
        var allConfirmButtons = FindAll<NConfirmButton>(screen);
        foreach (var btn in allConfirmButtons)
        {
            if (btn.IsEnabled && btn.IsVisibleInTree())
            {
                btn.ForceClick();
                return new Dictionary<string, object?>
                {
                    ["status"] = "ok",
                    ["message"] = "Confirming selection"
                };
            }
        }

        return Error("No confirm button is currently enabled - select more cards first");
    }

    private static Dictionary<string, object?> ExecuteCancelSelection()
    {
        var overlay = NOverlayStack.Instance?.Peek();

        // Handle choose-a-card screen (skip button)
        if (overlay is NChooseACardSelectionScreen chooseScreen)
        {
            var skipButton = chooseScreen.GetNodeOrNull<NClickableControl>("SkipButton");
            if (skipButton is { IsEnabled: true })
            {
                skipButton.ForceClick();
                return new Dictionary<string, object?>
                {
                    ["status"] = "ok",
                    ["message"] = "Skipping card choice"
                };
            }
            return Error("No skip option available - a card must be chosen");
        }

        if (overlay is not NCardGridSelectionScreen screen)
            return Error("No card selection screen is open");

        // If preview is showing, cancel back to selection
        foreach (var containerName in new[] { "%UpgradeSinglePreviewContainer", "%UpgradeMultiPreviewContainer", "%PreviewContainer", "%EnchantSinglePreviewContainer", "%EnchantMultiPreviewContainer" })
        {
            var container = screen.GetNodeOrNull<Godot.Control>(containerName);
            if (container?.Visible == true)
            {
                var cancelBtn = container.GetNodeOrNull<NBackButton>("Cancel")
                                ?? container.GetNodeOrNull<NBackButton>("%PreviewCancel");
                if (cancelBtn is { IsEnabled: true })
                {
                    cancelBtn.ForceClick();
                    return new Dictionary<string, object?>
                    {
                        ["status"] = "ok",
                        ["message"] = "Cancelling preview - returning to card selection"
                    };
                }
            }
        }

        // Close the screen entirely
        var closeButton = screen.GetNodeOrNull<NBackButton>("%Close");
        if (closeButton is { IsEnabled: true })
        {
            closeButton.ForceClick();
            return new Dictionary<string, object?>
            {
                ["status"] = "ok",
                ["message"] = "Closing card selection screen"
            };
        }

        return Error("No cancel/close button is currently enabled - selection may be mandatory");
    }

    private static Dictionary<string, object?> ExecuteSelectBundle(Dictionary<string, JsonElement> data)
    {
        var overlay = NOverlayStack.Instance?.Peek();
        if (overlay is not NChooseABundleSelectionScreen screen)
            return Error("No bundle selection screen is open");

        if (!data.TryGetValue("index", out var indexElem) || !indexElem.TryGetInt32Safe(out int index))
            return Error("Missing or invalid 'index' (bundle index must be an integer)");

        var previewContainer = screen.GetNodeOrNull<Godot.Control>("%BundlePreviewContainer");
        if (previewContainer?.Visible == true)
        {
            // Compatibility fallback for agents that repeat select_bundle after the
            // first call opens the preview. At this point the bundle has already
            // been chosen, so complete the pending preview instead of failing and
            // leaving the agent in a retry loop.
            return ExecuteConfirmBundleSelection();
        }

        var bundles = FindAll<NCardBundle>(screen);
        if (index < 0 || index >= bundles.Count)
            return Error($"Bundle index {index} out of range ({bundles.Count} bundles available)");

        bundles[index].Hitbox.ForceClick();
        return new Dictionary<string, object?>
        {
            ["status"] = "ok",
            ["message"] = $"Selecting bundle {index}"
        };
    }

    private static Dictionary<string, object?> ExecuteConfirmBundleSelection()
    {
        var overlay = NOverlayStack.Instance?.Peek();
        if (overlay is not NChooseABundleSelectionScreen screen)
            return Error("No bundle selection screen is open");

        var confirmButton = screen.GetNodeOrNull<NConfirmButton>("%Confirm");
        if (confirmButton is not { IsEnabled: true })
            return Error("Bundle confirm button is not enabled");

        confirmButton.ForceClick();
        return new Dictionary<string, object?>
        {
            ["status"] = "ok",
            ["message"] = "Confirming bundle selection"
        };
    }

    private static Dictionary<string, object?> ExecuteCancelBundleSelection()
    {
        var overlay = NOverlayStack.Instance?.Peek();
        if (overlay is not NChooseABundleSelectionScreen screen)
            return Error("No bundle selection screen is open");

        var cancelButton = screen.GetNodeOrNull<NBackButton>("%Cancel");
        if (cancelButton is not { IsEnabled: true })
            return Error("Bundle cancel button is not enabled");

        cancelButton.ForceClick();
        return new Dictionary<string, object?>
        {
            ["status"] = "ok",
            ["message"] = "Cancelling bundle selection"
        };
    }

    private static Dictionary<string, object?> ExecuteCombatSelectCard(Dictionary<string, JsonElement> data)
    {
        var hand = NPlayerHand.Instance;
        if (hand == null || !hand.IsInCardSelection)
            return Error("No in-combat card selection is active");

        // Upgrade selection is a single-card, two-step flow: select a card, then
        // press confirm. If an agent repeats combat_select_card after the first
        // selection, finish the pending upgrade instead of changing cards forever.
        if (hand.CurrentMode == NPlayerHand.Mode.UpgradeSelect)
        {
            var selectedContainer = hand.GetNodeOrNull<Godot.Control>("%SelectedHandCardContainer");
            var confirmBtn = hand.GetNodeOrNull<NConfirmButton>("%SelectModeConfirmButton");
            bool hasSelectedCard = selectedContainer != null
                && FindAll<NSelectedHandCardHolder>(selectedContainer).Any(h => h.CardModel != null);
            if (hasSelectedCard && confirmBtn?.IsEnabled == true)
                return ExecuteCombatConfirmSelection();
        }

        if (!data.TryGetValue("card_index", out var indexElem) || !indexElem.TryGetInt32Safe(out int index))
            return Error("Missing or invalid 'card_index' (index of the card in hand must be an integer)");

        var holders = GetValidHandActiveHolders(hand);
        if (index < 0 || index >= holders.Count)
            return Error($"Card index {index} out of range ({holders.Count} selectable cards)");

        var holder = holders[index];
        string cardName = SafeGetText(() => holder.CardModel?.Title) ?? "unknown";

        // Emit the Pressed signal - same path the game UI uses
        holder.EmitSignal(NCardHolder.SignalName.Pressed, holder);

        return new Dictionary<string, object?>
        {
            ["status"] = "ok",
            ["message"] = $"Selecting card from hand: {cardName}"
        };
    }

    private static Dictionary<string, object?> ExecuteCombatConfirmSelection()
    {
        var hand = NPlayerHand.Instance;
        if (hand == null || !hand.IsInCardSelection)
            return Error("No in-combat card selection is active");

        var confirmBtn = hand.GetNodeOrNull<NConfirmButton>("%SelectModeConfirmButton");
        if (confirmBtn == null || !confirmBtn.IsEnabled)
            return Error("Confirm button is not enabled - select more cards first");

        confirmBtn.ForceClick();

        return new Dictionary<string, object?>
        {
            ["status"] = "ok",
            ["message"] = "Confirming combat card selection"
        };
    }

    private static Dictionary<string, object?> ExecuteSelectRelic(Dictionary<string, JsonElement> data)
    {
        var overlay = NOverlayStack.Instance?.Peek();
        if (overlay is not NChooseARelicSelection screen)
            return Error("No relic selection screen is open");

        if (!data.TryGetValue("index", out var indexElem) || !indexElem.TryGetInt32Safe(out int index))
            return Error("Missing or invalid 'index' (relic index must be an integer)");

        var holders = GetValidRelicSelectionHolders(screen);
        if (index < 0 || index >= holders.Count)
            return Error($"Relic index {index} out of range ({holders.Count} relics available)");

        var holder = holders[index];
        string relicName = SafeGetText(() => holder.Relic?.Model?.Title) ?? "unknown";
        holder.ForceClick();

        return new Dictionary<string, object?>
        {
            ["status"] = "ok",
            ["message"] = $"Selecting relic: {relicName}"
        };
    }

    private static Dictionary<string, object?> ExecuteSkipRelicSelection()
    {
        var overlay = NOverlayStack.Instance?.Peek();
        if (overlay is not NChooseARelicSelection screen)
            return Error("No relic selection screen is open");

        var skipButton = screen.GetNodeOrNull<NClickableControl>("SkipButton");
        if (skipButton is not { IsEnabled: true })
            return Error("No skip option available");

        skipButton.ForceClick();

        return new Dictionary<string, object?>
        {
            ["status"] = "ok",
            ["message"] = "Skipping relic selection"
        };
    }

    private static Dictionary<string, object?> ExecuteClaimTreasureRelic(Dictionary<string, JsonElement> data)
    {
        var treasureUI = FindFirst<NTreasureRoom>(
            ((Godot.SceneTree)Godot.Engine.GetMainLoop()).Root);
        if (treasureUI == null)
            return Error("Treasure room is not open");

        var relicCollection = treasureUI.GetNodeOrNull<NTreasureRoomRelicCollection>("%RelicCollection");
        if (relicCollection?.Visible != true)
            return Error("Relic collection is not visible - chest may not be opened yet");

        if (!data.TryGetValue("index", out var indexElem) || !indexElem.TryGetInt32Safe(out int index))
            return Error("Missing or invalid 'index' (relic index must be an integer)");

        var holders = GetValidTreasureRelicHolders(relicCollection);

        if (index < 0 || index >= holders.Count)
            return Error($"Relic index {index} out of range ({holders.Count} relics available)");

        var holder = holders[index];
        string relicName = SafeGetText(() => holder.Relic?.Model?.Title) ?? "unknown";
        holder.ForceClick();

        return new Dictionary<string, object?>
        {
            ["status"] = "ok",
            ["message"] = $"Claiming treasure relic: {relicName}"
        };
    }

    private static Dictionary<string, object?> ExecuteCrystalSphereSetTool(Dictionary<string, JsonElement> data)
    {
        var overlay = NOverlayStack.Instance?.Peek();
        if (overlay is not NCrystalSphereScreen screen)
            return Error("Crystal Sphere screen is not open");

        if (!data.TryGetValue("tool", out var toolElem) || !toolElem.TryGetString(out var tool) || string.IsNullOrEmpty(tool))
            return Error("Missing or invalid 'tool' (expected 'big' or 'small')");

        var button = tool switch
        {
            "big" => screen.GetNodeOrNull<NClickableControl>("%BigDivinationButton"),
            "small" => screen.GetNodeOrNull<NClickableControl>("%SmallDivinationButton"),
            _ => null
        };

        if (button == null)
            return Error($"Unknown Crystal Sphere tool: {tool}");
        if (!button.Visible || !button.IsEnabled)
            return Error($"Crystal Sphere tool '{tool}' is not available");

        button.ForceClick();
        return new Dictionary<string, object?>
        {
            ["status"] = "ok",
            ["message"] = $"Setting Crystal Sphere tool to {tool}"
        };
    }

    private static Dictionary<string, object?> ExecuteCrystalSphereClickCell(Dictionary<string, JsonElement> data)
    {
        var overlay = NOverlayStack.Instance?.Peek();
        if (overlay is not NCrystalSphereScreen screen)
            return Error("Crystal Sphere screen is not open");

        if (!data.TryGetValue("x", out var xElem) || !xElem.TryGetInt32Safe(out int x))
            return Error("Missing or invalid 'x' (cell x-coordinate must be an integer)");
        if (!data.TryGetValue("y", out var yElem) || !yElem.TryGetInt32Safe(out int y))
            return Error("Missing or invalid 'y' (cell y-coordinate must be an integer)");

        var cell = FindAll<NCrystalSphereCell>(screen)
            .FirstOrDefault(c => c.Entity.X == x && c.Entity.Y == y);
        if (cell == null)
            return Error($"Crystal Sphere cell ({x}, {y}) was not found");
        if (!cell.Entity.IsHidden || !cell.Visible)
            return Error($"Crystal Sphere cell ({x}, {y}) is not clickable");

        cell.EmitSignal(NClickableControl.SignalName.Released, cell);
        return new Dictionary<string, object?>
        {
            ["status"] = "ok",
            ["message"] = $"Clicking Crystal Sphere cell ({x}, {y})"
        };
    }

    private static Dictionary<string, object?> ExecuteCrystalSphereProceed()
    {
        var overlay = NOverlayStack.Instance?.Peek();
        if (overlay is not NCrystalSphereScreen screen)
            return Error("Crystal Sphere screen is not open");

        var proceedButton = FindCrystalSphereProceedButton(screen);
        if (proceedButton == null)
            return Error("Crystal Sphere proceed button is not enabled");

        proceedButton.ForceClick();
        return new Dictionary<string, object?>
        {
            ["status"] = "ok",
            ["message"] = "Proceeding from Crystal Sphere"
        };
    }

    private static NProceedButton? FindCrystalSphereProceedButton(NCrystalSphereScreen screen)
    {
        var namedButton = screen.GetNodeOrNull<NProceedButton>("%ProceedButton");
        if (IsControlVisibleOrActionable(namedButton))
            return namedButton;

        return FindAll<NProceedButton>(screen)
            .FirstOrDefault(IsControlVisibleOrActionable);
    }

    private static Creature? ResolveTarget(ICombatState combatState, string entityId)
    {
        // Try to match by entity_id pattern: "model_entry_N"
        // First try matching by combat_id if it's a pure number
        if (uint.TryParse(entityId, out uint combatId))
        {
            var c = combatState.GetCreature(combatId);
            if (c is { IsAlive: true, Side: CombatSide.Enemy })
                return c;
            return null;
        }

        // Match by entity_id pattern (e.g., "spiny_toad_0")
        // We rebuild the entity IDs the same way as BuildEnemyState
        var entityCounts = new Dictionary<string, int>();
        foreach (var creature in combatState.Enemies)
        {
            if (!creature.IsAlive) continue;
            string baseId = creature.Monster?.Id.Entry ?? "unknown";
            if (!entityCounts.TryGetValue(baseId, out int count))
                count = 0;
            entityCounts[baseId] = count + 1;
            string generatedId = $"{baseId}_{count}";

            if (generatedId == entityId)
                return creature;
        }

        return null;
    }

    private static Creature? ResolveAllyTarget(ICombatState? combatState, IRunState runState, string targetId)
    {
        if (combatState != null && uint.TryParse(targetId, out uint combatId))
        {
            var c = combatState.GetCreature(combatId);
            if (c is { IsAlive: true, Side: CombatSide.Player })
                return c;
        }

        foreach (var p in runState.Players)
        {
            if (p.Creature is { IsAlive: true } creature)
            {
                if (string.Equals(p.Character?.Id.Entry, targetId, StringComparison.OrdinalIgnoreCase) ||
                    string.Equals(p.NetId.ToString(), targetId, StringComparison.OrdinalIgnoreCase) ||
                    string.Equals(p.Creature.CombatId.ToString(), targetId, StringComparison.OrdinalIgnoreCase))
                {
                    return creature;
                }
            }
        }

        return null;
    }

    internal static Dictionary<string, object?> ExecuteMenuSelect(string option, string? seed = null, int? ascension = null)
    {
        option = option.Trim();

        if (string.IsNullOrEmpty(option))
            return Error("Missing menu option");

        var tree = (Engine.GetMainLoop()) as SceneTree;
        if (tree?.Root == null)
            return Error("Cannot access scene tree");

        // Game over screen. Prefer the active overlay stack entry so hidden or
        // preloaded game-over nodes cannot hijack normal menu navigation.
        var gameOver = NOverlayStack.Instance?.Peek() as NGameOverScreen;
        gameOver ??= FindAll<NGameOverScreen>(tree.Root).FirstOrDefault(IsNodeVisible);
        if (gameOver != null)
        {
            if (string.Equals(option, "continue", System.StringComparison.OrdinalIgnoreCase))
                return ClickMenuButtonField(
                    gameOver,
                    "_continueButton",
                    "Advancing game over summary",
                    "Game-over continue button is not ready yet");

            if (string.Equals(option, "leaderboard", System.StringComparison.OrdinalIgnoreCase))
                return ClickMenuButtonField(
                    gameOver,
                    "_leaderboardButton",
                    "Advancing daily run leaderboard",
                    "Game-over leaderboard button is not ready yet");

            if (!string.Equals(option, "main_menu", System.StringComparison.OrdinalIgnoreCase))
                return Error($"Unknown game over option: {option}. Use: continue, leaderboard, main_menu");

            bool discoveredEpochs = false;
            try
            {
                var discMethod = gameOver.GetType().GetMethod(
                    "DiscoveredAnyEpochs",
                    System.Reflection.BindingFlags.Public |
                    System.Reflection.BindingFlags.NonPublic |
                    System.Reflection.BindingFlags.Instance);
                if (discMethod?.Invoke(gameOver, null) is bool discVal)
                    discoveredEpochs = discVal;
            }
            catch { }

            if (GetInstanceFieldValue(gameOver, "_mainMenuButton") is not NClickableControl mmBtn || !mmBtn.IsEnabled || !IsNodeVisible(mmBtn))
            {
                return Error("Game-over main menu button is not ready yet");
            }

            if (!discoveredEpochs)
            {
                var result = ClickMenuButtonField(gameOver, "_mainMenuButton", "Returning to main menu");
                if ((string?)result["status"] == "ok")
                    return result;
            }
            else
            {
                // Avoid OnMainMenuButtonPressed -> OpenTimeline() when unrevealed epochs exist;
                // disable button and invoke ReturnToMainMenu() directly so unlocks remain safe for manual reveal.
                mmBtn.Disable();
            }

            var returnMethod = gameOver.GetType().GetMethod(
                "ReturnToMainMenu",
                System.Reflection.BindingFlags.Public |
                System.Reflection.BindingFlags.NonPublic |
                System.Reflection.BindingFlags.Instance);
            if (returnMethod != null)
            {
                returnMethod.Invoke(gameOver, null);
                return new Dictionary<string, object?>
                {
                    ["status"] = "ok",
                    ["message"] = discoveredEpochs
                        ? "Returning to main menu (skipped automatic Timeline open for unrevealed epochs)"
                        : "Returning to main menu"
                };
            }

            return Error("Game-over main_menu option is not available");
        }

        // Tutorial/FTUE popup - "Enable Tutorials?" dialog
        var tutorialFtue = FindVisibleAcceptTutorialsFtue(tree.Root);
        if (tutorialFtue != null && IsFtueNodeActive(tutorialFtue))
        {
            if (!string.Equals(option, "yes", System.StringComparison.OrdinalIgnoreCase) &&
                !string.Equals(option, "no", System.StringComparison.OrdinalIgnoreCase))
            {
                return Error($"Unknown tutorial prompt option: {option}. Use: yes, no");
            }

            var popup = GetInstanceFieldValue(tutorialFtue, "_verticalPopup") as NVerticalPopup;
            if (popup != null)
            {
                var isYes = string.Equals(option, "yes", System.StringComparison.OrdinalIgnoreCase);
                var btn = isYes ? popup.YesButton : popup.NoButton;
                if (btn is NClickableControl clickable &&
                    IsPopupButtonActionable(clickable))
                {
                    clickable.ForceClick();
                    return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = $"Tutorials: {(isYes ? "enabled" : "disabled")}" };
                }
            }
            return Error("Tutorial popup visible but buttons not accessible");
        }

        // Any other FTUE/tutorial popup with a confirm button.
        var ftue = FindVisibleGenericFtue(tree.Root);
        if (ftue != null)
        {
            if (!string.Equals(option, "advance", System.StringComparison.OrdinalIgnoreCase) &&
                !string.Equals(option, "proceed", System.StringComparison.OrdinalIgnoreCase))
            {
                return Error($"Unknown tutorial option: {option}. Use: advance, proceed");
            }

            var ftueClickable = FindFtueAdvanceButton(ftue);
            if (ftueClickable != null)
            {
                ftueClickable.ForceClick();
                return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = "Dismissed tutorial popup" };
            }

            return Error("Tutorial popup visible but no actionable advance/proceed control is available; retry after the next state poll");
        }

        // Generic blocking menu popups, such as the first-run warning that appears
        // over character select on fresh profiles.
        var verticalPopup = FindVisibleVerticalPopup(tree.Root);
        if (verticalPopup != null)
            return ExecutePopupOption(GetPopupOptions(verticalPopup), option);

        var popupButtonOptions = GetVisiblePopupButtonOptions(tree.Root);
        if (popupButtonOptions.Count > 0)
            return ExecutePopupOption(popupButtonOptions, option);

        // Timeline screen - advance through epoch reveals.
        var timelineScreen = FindFirst<NTimelineScreen>(tree.Root);
        if (timelineScreen != null && IsNodeVisible(timelineScreen))
        {
            if (string.Equals(option, "advance", System.StringComparison.OrdinalIgnoreCase) ||
                string.Equals(option, "proceed", System.StringComparison.OrdinalIgnoreCase))
            {
                // Check for timeline tutorial screen (first-time "Proceed" button).
                var tutorial = FindFirst<NTimelineTutorial>(tree.Root);
                if (tutorial != null && IsNodeVisible(tutorial))
                {
                    var ackBtn = GetInstanceFieldValue(tutorial, "_acknowledgeButton");
                    if (ackBtn is NClickableControl ackClickable &&
                        ackClickable.IsEnabled &&
                        IsNodeVisible(ackClickable))
                    {
                        ackClickable.ForceClick();
                        return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = "Clicked tutorial proceed button" };
                    }
                }

                // Check for confirm button
                var confirmBtn = FindFirst<NConfirmButton>(tree.Root);
                if (confirmBtn != null && IsNodeVisible(confirmBtn) && confirmBtn.IsEnabled)
                {
                    confirmBtn.ForceClick();
                    return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = "Clicked confirm button" };
                }

                // Check for any clickable proceed button
                var proceedBtn = FindFirst<NProceedButton>(tree.Root);
                if (proceedBtn != null && IsNodeVisible(proceedBtn) && proceedBtn.IsEnabled)
                {
                    proceedBtn.ForceClick();
                    return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = "Clicked proceed button" };
                }

                // Check for inspect screen (epoch detail view) - close it.
                var inspectScreen = FindFirst<NEpochInspectScreen>(tree.Root);
                if (inspectScreen != null && IsNodeVisible(inspectScreen))
                {
                    var closeBtn = GetInstanceFieldValue(inspectScreen, "_closeButton");
                    if (closeBtn is NClickableControl closeClickable &&
                        closeClickable.IsEnabled &&
                        IsNodeVisible(closeClickable))
                    {
                        closeClickable.ForceClick();
                        return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = "Closed epoch inspect screen" };
                    }
                    inspectScreen.Close();
                    return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = "Closed epoch inspect screen" };
                }

                // Check for queued unlock screens.
                var queuedUnlockResult = TryHandleQueuedTimelineUnlock(timelineScreen);
                if (queuedUnlockResult != null)
                    return queuedUnlockResult;

                var unrevealedEpochs = GetProgressEpochIdsByState("Obtained", "ObtainedNoSlot");
                if (unrevealedEpochs.Count > 0)
                    return new Dictionary<string, object?>
                    {
                        ["status"] = "ok",
                        ["message"] = "Epoch unlocks are obtained but not revealed; not forcing timeline reveal from automation",
                        ["pending_epoch_ids"] = unrevealedEpochs,
                        ["manual_action_required"] = true,
                        ["done"] = true
                    };

                return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = "No more epochs to advance", ["done"] = true };
            }
            else if (string.Equals(option, "back", System.StringComparison.OrdinalIgnoreCase))
            {
                // Try NBackButton directly on NTimelineScreen
                var backBtn = GetInstanceFieldValue(timelineScreen, "_backButton");
                if (backBtn is NClickableControl backClickable)
                {
                    if (backClickable.IsEnabled)
                    {
                        backClickable.ForceClick();
                        return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = "Going back from timeline" };
                    }
                }
                // Try the submenu stack
                var stack = GetInstanceFieldValue(timelineScreen, "_stack");
                if (stack != null)
                {
                    var popMethod = stack.GetType().GetMethod("Pop");
                    popMethod?.Invoke(stack, null);
                    return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = "Popped timeline from stack" };
                }
                return Error("Back button not available on timeline");
            }
            return Error($"Unknown timeline option: {option}. Use: advance, back");
        }

        // Multiplayer Join Friend screen — friend list, refresh, back, or join_<index>/<player_id>.
        var joinScreen = FindFirst<NJoinFriendScreen>(tree.Root);
        if (joinScreen != null && IsNodeVisible(joinScreen))
        {
            return ExecuteJoinScreenMenuOption(joinScreen, option);
        }

        // Multiplayer Load Game lobby — confirm/embark/unready/back to resume saved MP run.
        var loadLobby = FindFirst<NMultiplayerLoadGameScreen>(tree.Root);
        if (loadLobby != null && IsNodeVisible(loadLobby))
        {
            return ExecuteLoadLobbyMenuOption(loadLobby, option);
        }

        // Character select can outlive or be mounted separately from NMainMenu,
        // so handle it before main-menu-specific routing.
        var dailyScreen = FindFirst<NDailyRunScreen>(tree.Root);
        if (dailyScreen != null && IsNodeVisible(dailyScreen))
        {
            if (string.Equals(option, "back", System.StringComparison.OrdinalIgnoreCase))
                return ClickMenuButtonField(dailyScreen, "_backButton", "Going back from daily run", "Back button is not available");
            if (string.Equals(option, "confirm", System.StringComparison.OrdinalIgnoreCase) || string.Equals(option, "embark", System.StringComparison.OrdinalIgnoreCase))
                return ClickMenuButtonField(dailyScreen, "_embarkButton", "Embarking on daily run", "Embark button is not available");
            return Error($"Unknown daily run option: {option}. Use: embark, confirm, back");
        }

        var customScreen = FindFirst<NCustomRunScreen>(tree.Root);
        if (customScreen != null && IsNodeVisible(customScreen))
        {
            return ExecuteCustomRunMenuOption(customScreen, option, seed, ascension);
        }

        var blitzScreen = FindFirst<NBlitzScreen>(tree.Root);
        if (blitzScreen != null && IsNodeVisible(blitzScreen))
        {
            return ExecuteBlitzScreenMenuOption(blitzScreen, option, seed, ascension);
        }

        var dreadScreen = FindFirst<NDreadScreen>(tree.Root);
        if (dreadScreen != null && IsNodeVisible(dreadScreen))
        {
            return ExecuteDreadScreenMenuOption(dreadScreen, option, seed, ascension);
        }
        var charSelect = FindFirst<NCharacterSelectScreen>(tree.Root);
        if (charSelect != null && IsNodeVisible(charSelect))
        {
            return ExecuteCharacterSelectMenuOption(charSelect, option, seed, ascension);
        }

        var profileScreen = FindFirst<NProfileScreen>(tree.Root);
        if (profileScreen != null && IsNodeVisible(profileScreen))
        {
            return ExecuteProfileSelectMenuOption(profileScreen, option);
        }

        var compendiumSubmenu = FindFirst<NCompendiumSubmenu>(tree.Root);
        if (compendiumSubmenu != null && IsNodeVisible(compendiumSubmenu))
        {
            if (string.Equals(option, "back", System.StringComparison.OrdinalIgnoreCase))
                return ClickMenuButtonField(compendiumSubmenu, "_backButton", "Going back from compendium", "Back button is not available");
            return Error($"Unknown compendium option: {option}. Use: back");
        }

        var settingsScreen = FindFirst<NSettingsScreen>(tree.Root);
        if (settingsScreen != null && IsNodeVisible(settingsScreen))
        {
            if (string.Equals(option, "back", System.StringComparison.OrdinalIgnoreCase))
                return ClickMenuButtonField(settingsScreen, "_backButton", "Going back from settings", "Back button is not available");
            return Error($"Unknown settings option: {option}. Use: back");
        }

        // Main menu — click a menu button
        var mainMenu = FindFirst<NMainMenu>(tree.Root);
        if (mainMenu != null)
        {
            // Check if we're on singleplayer submenu
            var spSubmenu = FindFirst<NSingleplayerSubmenu>(tree.Root);
            if (spSubmenu != null && IsNodeVisible(spSubmenu))
            {
                if (string.Equals(option, "back", System.StringComparison.OrdinalIgnoreCase))
                {
                    return ClickMenuButtonField(spSubmenu, "_backButton", "Going back", "Back button is not available");
                }

                var fieldName = option.ToLowerInvariant() switch
                {
                    "standard" => "_standardButton",
                    "daily" => "_dailyButton",
                    "custom" => "_customButton",
                    "blitz" => "_blitzButton",
                    "dread" => "_dreadButton",
                    _ => null
                };
                if (fieldName == null)
                    return Error($"Unknown singleplayer option: {option}. Use: standard, daily, custom, blitz, dread, back");

                return ClickMenuButtonField(spSubmenu, fieldName, $"Selected {option}", $"Option '{option}' is not available (locked)");
            }

            // Check if we're on multiplayer host submenu
            var mpHostSubmenu = FindFirst<NMultiplayerHostSubmenu>(tree.Root);
            if (mpHostSubmenu != null && IsNodeVisible(mpHostSubmenu))
            {
                if (string.Equals(option, "back", System.StringComparison.OrdinalIgnoreCase))
                {
                    return ClickMenuButtonField(mpHostSubmenu, "_backButton", "Going back", "Back button is not available");
                }

                var fieldName = option.ToLowerInvariant() switch
                {
                    "standard" => "_standardButton",
                    "daily" => "_dailyButton",
                    "custom" => "_customButton",
                    _ => null
                };
                if (fieldName == null)
                    return Error($"Unknown multiplayer host option: {option}. Use: standard, daily, custom, back");

                return ClickMenuButtonField(mpHostSubmenu, fieldName, $"Selected {option}", $"Option '{option}' is not available (locked)");
            }

            // Check if we're on multiplayer submenu
            var mpSubmenu = FindFirst<NMultiplayerSubmenu>(tree.Root);
            if (mpSubmenu != null && IsNodeVisible(mpSubmenu))
            {
                if (string.Equals(option, "back", System.StringComparison.OrdinalIgnoreCase))
                {
                    return ClickMenuButtonField(mpSubmenu, "_backButton", "Going back", "Back button is not available");
                }

                var fieldName = option.ToLowerInvariant() switch
                {
                    "host" => "_hostButton",
                    "join" => "_joinButton",
                    "load" => "_loadButton",
                    "abandon" => "_abandonButton",
                    _ => null
                };
                if (fieldName == null)
                    return Error($"Unknown multiplayer option: {option}. Use: host, join, load, abandon, back");

                return ClickMenuButtonField(mpSubmenu, fieldName, $"Selected {option}", $"Option '{option}' is not available");
            }

            // Main menu buttons
            var normalizedMainMenuOption = option.ToLowerInvariant();
            if (normalizedMainMenuOption == "timeline")
            {
                var unrevealedEpochs = GetProgressEpochIdsByState("Obtained", "ObtainedNoSlot");
                if (unrevealedEpochs.Count > 0)
                    return TimelineUnlocksNeedManualReveal(unrevealedEpochs);
            }

            var menuFieldName = normalizedMainMenuOption switch
            {
                "singleplayer" => "_singleplayerButton",
                "multiplayer" => "_multiplayerButton",
                "compendium" => "_compendiumButton",
                "timeline" => "_timelineButton",
                "settings" => "_settingsButton",
                "continue" => "_continueButton",
                "abandon_run" => "_abandonRunButton",
                "quit" => "_quitButton",
                _ => null
            };
            if (menuFieldName == null)
                return Error($"Unknown menu option: {option}");

            return ClickMenuButtonField(mainMenu, menuFieldName, $"Selected {option}", $"Option '{option}' is not available");
        }

        return Error("Not on a menu screen");
    }

    private static Dictionary<string, object?> TimelineUnlocksNeedManualReveal(List<string> unrevealedEpochs)
    {
        return new Dictionary<string, object?>
        {
            ["status"] = "error",
            ["error"] = "Timeline has obtained epochs that still need to be revealed manually; not opening Timeline because this game state logs invalid unlock-state errors when entered through automation",
            ["pending_epoch_ids"] = unrevealedEpochs,
            ["manual_action_required"] = true
        };
    }

    private static Dictionary<string, object?> ExecutePopupOption(
        List<(string Name, NClickableControl Button)> options,
        string option)
    {
        foreach (var candidate in options)
        {
            bool matches = string.Equals(candidate.Name, option, System.StringComparison.OrdinalIgnoreCase);
            if (!matches && candidate.Button is NPopupYesNoButton yn)
            {
                matches = yn.IsYes
                    ? (string.Equals(option, "yes", System.StringComparison.OrdinalIgnoreCase) || string.Equals(option, "confirm", System.StringComparison.OrdinalIgnoreCase))
                    : (string.Equals(option, "no", System.StringComparison.OrdinalIgnoreCase) || string.Equals(option, "cancel", System.StringComparison.OrdinalIgnoreCase));
            }
            if (!matches)
                continue;

            if (!IsPopupButtonActionable(candidate.Button))
                return Error($"Popup option '{candidate.Name}' is disabled");

            candidate.Button.ForceClick();
            return new Dictionary<string, object?>
            {
                ["status"] = "ok",
                ["message"] = $"Selected popup option: {candidate.Name}"
            };
        }

        return Error($"Popup option '{option}' is not actionable. Use: {string.Join(", ", options.Select(candidate => candidate.Name))}");
    }

    private static Dictionary<string, object?> ExecuteProfileSelectMenuOption(
        NProfileScreen profileScreen,
        string option)
    {
        if (string.Equals(option, "back", System.StringComparison.OrdinalIgnoreCase))
        {
            var backBtn = GetInstanceFieldValue(profileScreen, "_backButton")
                ?? FindFirst<NBackButton>(profileScreen);
            if (backBtn is NClickableControl backClickable &&
                backClickable.IsEnabled &&
                IsNodeVisible(backClickable))
            {
                backClickable.ForceClick();
                return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = "Going back from profile select" };
            }
            return Error("Back button not available on profile select");
        }

        var normalized = option.ToLowerInvariant();
        if (normalized.StartsWith("profile_", System.StringComparison.Ordinal))
            normalized = normalized["profile_".Length..];
        else if (normalized.StartsWith("slot_", System.StringComparison.Ordinal))
            normalized = normalized["slot_".Length..];

        if (int.TryParse(normalized, out var profileId))
            return ExecuteProfileAction("switch", profileId);

        return Error($"Unknown profile select option: {option}. Use: profile_1, profile_2, profile_3, back");
    }

    private static Dictionary<string, object?> ExecuteJoinScreenMenuOption(
        NJoinFriendScreen joinScreen,
        string option)
    {
        var normalized = option.ToLowerInvariant();

        if (normalized == "back")
        {
            return ClickMenuButtonField(joinScreen, "_backButton", "Going back from join screen", "Back button is not available");
        }

        if (normalized == "refresh")
        {
            var refreshBtn = GetInstanceFieldValue(joinScreen, "_refreshButton") as NClickableControl;
            if (refreshBtn != null && refreshBtn.IsEnabled && IsNodeVisible(refreshBtn))
            {
                refreshBtn.ForceClick();
                return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = "Refreshing friend list" };
            }
            return Error("Refresh button not available");
        }

        // join_<index> or join_<player_id>
        if (normalized.StartsWith("join_", System.StringComparison.Ordinal))
        {
            var key = normalized["join_".Length..];
            var buttonContainer = GetInstanceFieldValue(joinScreen, "_buttonContainer") as Control;
            if (buttonContainer == null)
                return Error("Friend list container not available");

            // Build the in-order friend list once
            var friendButtons = new List<NJoinFriendButton>();
            foreach (var child in buttonContainer.GetChildren())
            {
                if (child is NJoinFriendButton fbtn)
                    friendButtons.Add(fbtn);
            }

            if (friendButtons.Count == 0)
                return Error("No friends with open lobbies. Use 'refresh' to retry.");

            // Try as index first
            if (int.TryParse(key, out int idx))
            {
                if (idx < 0 || idx >= friendButtons.Count)
                    return Error($"Friend index {idx} out of range (0..{friendButtons.Count - 1})");
                if (!friendButtons[idx].IsEnabled)
                    return Error($"Friend at index {idx} is not joinable right now");
                friendButtons[idx].ForceClick();
                return new Dictionary<string, object?>
                {
                    ["status"] = "ok",
                    ["message"] = $"Joining friend at index {idx}"
                };
            }

            // Otherwise treat as ulong player id
            if (ulong.TryParse(key, out ulong playerId))
            {
                var match = friendButtons.FirstOrDefault(b => b.PlayerId == playerId);
                if (match == null)
                    return Error($"No friend with player_id {playerId} in current list. Available indices: 0..{friendButtons.Count - 1}");
                if (!match.IsEnabled)
                    return Error($"Friend {playerId} is not joinable right now");
                match.ForceClick();
                return new Dictionary<string, object?>
                {
                    ["status"] = "ok",
                    ["message"] = $"Joining friend {playerId}"
                };
            }

            return Error($"Unknown join target: '{key}'. Use join_<index> (e.g. join_0) or join_<player_id>.");
        }

        return Error($"Unknown join screen option: {option}. Use: refresh, back, join_<index>, join_<player_id>");
    }

    private static Dictionary<string, object?> ExecuteLoadLobbyMenuOption(
        NMultiplayerLoadGameScreen loadLobby,
        string option)
    {
        var normalized = option.ToLowerInvariant();

        if (normalized == "confirm" || normalized == "embark" || normalized == "ready")
        {
            var confirmBtn = GetInstanceFieldValue(loadLobby, "_confirmButton") as NClickableControl;
            if (confirmBtn != null && confirmBtn.IsEnabled && IsNodeVisible(confirmBtn))
            {
                confirmBtn.ForceClick();
                return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = "Readied up to load saved MP run" };
            }
            return Error("Confirm button not available — already ready, or lobby not yet initialized");
        }

        if (normalized == "unready")
        {
            var unreadyBtn = GetInstanceFieldValue(loadLobby, "_unreadyButton") as NClickableControl;
            if (unreadyBtn != null && unreadyBtn.IsEnabled && IsNodeVisible(unreadyBtn))
            {
                unreadyBtn.ForceClick();
                return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = "Retracted ready vote" };
            }
            return Error("Unready button not available — you have not confirmed yet");
        }

        if (normalized == "back")
        {
            return ClickMenuButtonField(loadLobby, "_backButton", "Going back from load lobby", "Back button is not available");
        }

        return Error($"Unknown load lobby option: {option}. Use: confirm, embark, unready, back");
    }

    private static int ApplyAscensionLevel(StartRunLobby? lobby, NAscensionPanel? panel, int requested)
    {
        int maxAsc = lobby?.MaxAscension ?? (panel != null && GetInstanceFieldValue(panel, "_maxAscension") is int m ? m : 10);
        int clamped = System.Math.Clamp(requested, 0, System.Math.Max(0, maxAsc));
        if (lobby != null)
        {
            lobby.SyncAscensionChange(clamped);
        }
        if (panel != null)
        {
            panel.SetAscensionLevel(clamped);
        }
        return clamped;
    }

    private static Dictionary<string, object?> HandleAscensionOption(StartRunLobby? lobby, NAscensionPanel? panel, string option)
    {
        int maxAsc = lobby?.MaxAscension ?? (panel != null && GetInstanceFieldValue(panel, "_maxAscension") is int m ? m : 10);
        var suffix = option["ascension_".Length..].Trim();
        int target;
        if (string.Equals(suffix, "max", System.StringComparison.OrdinalIgnoreCase))
            target = maxAsc;
        else if (!int.TryParse(suffix, out target))
            return Error($"Invalid ascension option '{option}'. Use ascension_max or ascension_<N>.");
        int applied = ApplyAscensionLevel(lobby, panel, target);
        return new Dictionary<string, object?>
        {
            ["status"] = "ok",
            ["ascension"] = applied,
            ["max_ascension"] = maxAsc,
            ["message"] = $"Set ascension to {applied} (max {maxAsc})"
        };
    }

    private static Dictionary<string, object?> ExecuteCharacterSelectMenuOption(
        NCharacterSelectScreen charSelect,
        string option,
        string? seed,
        int? ascension = null)
    {
        var spAscPanel = GetInstanceFieldValue(charSelect, "_ascensionPanel") as NAscensionPanel;
        if (option.StartsWith("ascension_", System.StringComparison.OrdinalIgnoreCase))
        {
            return HandleAscensionOption(charSelect.Lobby, spAscPanel, option);
        }
        if (ascension.HasValue)
        {
            ApplyAscensionLevel(charSelect.Lobby, spAscPanel, ascension.Value);
        }
        if (string.Equals(option, "back", System.StringComparison.OrdinalIgnoreCase))
        {
            // _backButton leaves the lobby (and disconnects in MP). _unreadyButton is a
            // separate control that only becomes enabled after the player has hit
            // confirm/embark in MP — it retracts the ready vote without leaving. Surface
            // them as distinct options so callers can pick deliberately. Fall back to
            // unready when only it is actionable so older callers don't get stuck.
            var backBtn = GetInstanceFieldValue(charSelect, "_backButton") as NClickableControl;
            if (backBtn != null && backBtn.IsEnabled && IsControlVisibleOrActionable(backBtn))
            {
                backBtn.ForceClick();
                return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = "Going back" };
            }
            var unreadyFallback = GetInstanceFieldValue(charSelect, "_unreadyButton") as NClickableControl;
            if (unreadyFallback != null && unreadyFallback.IsEnabled && IsControlVisibleOrActionable(unreadyFallback))
            {
                unreadyFallback.ForceClick();
                return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = "Retracted ready vote (back fell through to unready)" };
            }
            return Error("Back button not available");
        }

        if (string.Equals(option, "unready", System.StringComparison.OrdinalIgnoreCase))
        {
            var unreadyBtn = GetInstanceFieldValue(charSelect, "_unreadyButton") as NClickableControl;
            if (unreadyBtn != null && unreadyBtn.IsEnabled && IsControlVisibleOrActionable(unreadyBtn))
            {
                unreadyBtn.ForceClick();
                return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = "Retracted ready vote" };
            }
            return Error("Unready button not available — you have not confirmed yet");
        }

        if (string.Equals(option, "confirm", System.StringComparison.OrdinalIgnoreCase) ||
            string.Equals(option, "embark", System.StringComparison.OrdinalIgnoreCase))
        {
            if (!string.IsNullOrWhiteSpace(seed))
            {
                seed = seed.Trim();
                if (charSelect.Lobby == null)
                {
                    return Error("Seeded embark is not supported for standard singleplayer from this API. Seed was not applied and the run was not started.");
                }

                if (!TryApplySeed(charSelect.Lobby, seed))
                {
                    return Error("Seeded embark failed before starting the run: invalid or unavailable lobby.");
                }
            }

            var embarkBtn = GetInstanceFieldValue(charSelect, "_embarkButton");
            if (embarkBtn is NClickableControl embarkClickable && embarkClickable.IsEnabled)
            {
                var msg = string.IsNullOrEmpty(seed) ? "Embarking on run" : $"Embarking on run (seed: {seed})";
                embarkClickable.ForceClick();
                return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = msg };
            }
            return Error("Embark button not available — select a character first");
        }

        if (string.Equals(option, "RANDOM_CHARACTER", System.StringComparison.OrdinalIgnoreCase) ||
            string.Equals(option, "random", System.StringComparison.OrdinalIgnoreCase))
        {
            var randomBtn = GetInstanceFieldValue(charSelect, "_randomCharacterButton") as NCharacterSelectButton;
            if (randomBtn == null || !IsNodeVisible(randomBtn) || randomBtn.IsLocked)
                return Error("Random character is not unlocked on the current save profile");
            randomBtn.Select();
            if (ascension.HasValue)
                ApplyAscensionLevel(charSelect.Lobby, spAscPanel, ascension.Value);
            return new Dictionary<string, object?>
            {
                ["status"] = "ok",
                ["message"] = "Selected Random Character. Use 'confirm' to embark."
            };
        }
        var buttons = FindAll<NCharacterSelectButton>(charSelect);
        foreach (var btn in buttons)
        {
            if (btn.Character != null && (
                string.Equals(btn.Character.Id.Entry, option, System.StringComparison.OrdinalIgnoreCase) ||
                string.Equals(SafeGetText(() => btn.Character.Title), option, System.StringComparison.OrdinalIgnoreCase)))
            {
                if (btn.IsLocked)
                    return Error($"Character '{option}' is locked");
                btn.Select();
                if (ascension.HasValue)
                    ApplyAscensionLevel(charSelect.Lobby, spAscPanel, ascension.Value);
                return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = $"Selected {SafeGetText(() => btn.Character.Title)}. Use 'confirm' to embark." };
            }
        }
        return Error($"Character '{option}' not found. Available: {string.Join(", ", buttons.Where(b => !b.IsLocked).Select(b => b.Character?.Id.Entry))}");
    }

    private static Dictionary<string, object?> ExecuteCustomRunMenuOption(
        NCustomRunScreen customScreen,
        string option,
        string? seed,
        int? ascension = null)
    {
        if (string.Equals(option, "back", System.StringComparison.OrdinalIgnoreCase))
            return ClickMenuButtonField(customScreen, "_backButton", "Going back from custom run", "Back button is not available");

        var cLobby = customScreen.Lobby;
        var cAscPanel = GetInstanceFieldValue(customScreen, "_ascensionPanel") as NAscensionPanel;
        if (option.StartsWith("ascension_", System.StringComparison.OrdinalIgnoreCase))
            return HandleAscensionOption(cLobby, cAscPanel, option);
        if (ascension.HasValue)
            ApplyAscensionLevel(cLobby, cAscPanel, ascension.Value);

        if (string.Equals(option, "confirm", System.StringComparison.OrdinalIgnoreCase) ||
            string.Equals(option, "embark", System.StringComparison.OrdinalIgnoreCase))
        {
            if (!string.IsNullOrWhiteSpace(seed))
            {
                if (!TryApplySeed(cLobby, seed.Trim()))
                    return Error($"Failed to apply custom run seed '{seed.Trim()}'");
            }
            return ClickMenuButtonField(customScreen, "_confirmButton", "Embarking on custom run", "Confirm button is not available");
        }

        if (string.Equals(option, "RANDOM_CHARACTER", System.StringComparison.OrdinalIgnoreCase) ||
            string.Equals(option, "random", System.StringComparison.OrdinalIgnoreCase))
        {
            var rndBtn = GetInstanceFieldValue(customScreen, "_randomizeButton") as NClickableControl;
            if (rndBtn != null && rndBtn.IsEnabled && IsNodeVisible(rndBtn))
            {
                rndBtn.ForceClick();
                if (ascension.HasValue)
                    ApplyAscensionLevel(cLobby, cAscPanel, ascension.Value);
                return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = "Randomized custom run character. Use 'confirm' to embark." };
            }
            var fallbackBtns = FindAll<NCharacterSelectButton>(customScreen).Where(b => !b.IsLocked && !b.IsRandom).ToList();
            if (fallbackBtns.Count > 0)
            {
                fallbackBtns[0].Select();
                return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = $"Selected {SafeGetText(() => fallbackBtns[0].Character.Title)}. Use 'confirm' to embark." };
            }
            return Error("Randomize character button is not available on custom run screen");
        }

        var buttons = FindAll<NCharacterSelectButton>(customScreen);
        foreach (var btn in buttons)
        {
            if (btn.IsRandom)
                continue;
            if (btn.Character != null && (
                string.Equals(btn.Character.Id.Entry, option, System.StringComparison.OrdinalIgnoreCase) ||
                string.Equals(SafeGetText(() => btn.Character.Title), option, System.StringComparison.OrdinalIgnoreCase)))
            {
                if (btn.IsLocked)
                    return Error($"Character '{option}' is locked");
                btn.Select();
                if (ascension.HasValue)
                    ApplyAscensionLevel(cLobby, cAscPanel, ascension.Value);
                return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = $"Selected {SafeGetText(() => btn.Character.Title)}. Use 'confirm' to embark." };
            }
        }

        return Error($"Unknown custom run option: {option}. Use: embark, confirm, back, ascension_<N>, RANDOM_CHARACTER, or character id");
    }

    private static Dictionary<string, object?> ExecuteBlitzScreenMenuOption(
        NBlitzScreen blitzScreen,
        string option,
        string? seed,
        int? ascension = null)
    {
        var bLobby = blitzScreen.Lobby;
        var bAscPanel = GetInstanceFieldValue(blitzScreen, "_ascensionPanel") as NAscensionPanel;
        if (option.StartsWith("ascension_", System.StringComparison.OrdinalIgnoreCase))
            return HandleAscensionOption(bLobby, bAscPanel, option);
        if (ascension.HasValue)
            ApplyAscensionLevel(bLobby, bAscPanel, ascension.Value);

        if (string.Equals(option, "back", System.StringComparison.OrdinalIgnoreCase))
            return ClickMenuButtonField(blitzScreen, "_backButton", "Going back from blitz", "Back button is not available");
        if (string.Equals(option, "unready", System.StringComparison.OrdinalIgnoreCase))
            return ClickMenuButtonField(blitzScreen, "_unreadyButton", "Retracted ready vote", "Unready button is not available");
        if (string.Equals(option, "confirm", System.StringComparison.OrdinalIgnoreCase) ||
            string.Equals(option, "embark", System.StringComparison.OrdinalIgnoreCase))
        {
            if (!string.IsNullOrWhiteSpace(seed))
            {
                if (!TryApplySeed(bLobby, seed.Trim()))
                    return Error($"Failed to apply blitz run seed '{seed.Trim()}'");
            }
            return ClickMenuButtonField(blitzScreen, "_embarkButton", "Embarking on blitz run", "Embark button not available — select a character first");
        }
        if (string.Equals(option, "RANDOM_CHARACTER", System.StringComparison.OrdinalIgnoreCase) ||
            string.Equals(option, "random", System.StringComparison.OrdinalIgnoreCase))
        {
            var randomBtn = GetInstanceFieldValue(blitzScreen, "_randomCharacterButton") as NCharacterSelectButton;
            if (randomBtn == null || !IsNodeVisible(randomBtn) || randomBtn.IsLocked)
                return Error("Random character is not unlocked on the current save profile");
            randomBtn.Select();
            if (ascension.HasValue)
                ApplyAscensionLevel(bLobby, bAscPanel, ascension.Value);
            return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = "Selected Random Character (Blitz). Use 'confirm' to embark." };
        }
        var buttons = FindAll<NCharacterSelectButton>(blitzScreen);
        foreach (var btn in buttons)
        {
            if (btn.IsRandom)
                continue;
            if (btn.Character != null && (
                string.Equals(btn.Character.Id.Entry, option, System.StringComparison.OrdinalIgnoreCase) ||
                string.Equals(SafeGetText(() => btn.Character.Title), option, System.StringComparison.OrdinalIgnoreCase)))
            {
                if (btn.IsLocked)
                    return Error($"Character '{option}' is locked");
                btn.Select();
                if (ascension.HasValue)
                    ApplyAscensionLevel(bLobby, bAscPanel, ascension.Value);
                return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = $"Selected {SafeGetText(() => btn.Character.Title)} (Blitz). Use 'confirm' to embark." };
            }
        }
        return Error($"Character '{option}' not found on Blitz screen.");
    }

    private static Dictionary<string, object?> ExecuteDreadScreenMenuOption(
        NDreadScreen dreadScreen,
        string option,
        string? seed,
        int? ascension = null)
    {
        if (string.Equals(option, "back", System.StringComparison.OrdinalIgnoreCase))
            return ClickMenuButtonField(dreadScreen, "_backButton", "Going back from dread", "Back button is not available");
        if (string.Equals(option, "unready", System.StringComparison.OrdinalIgnoreCase))
            return ClickMenuButtonField(dreadScreen, "_unreadyButton", "Retracted ready vote", "Unready button is not available");
        if (option.StartsWith("ascension_", System.StringComparison.OrdinalIgnoreCase))
            return new Dictionary<string, object?> { ["status"] = "ok", ["ascension"] = 0, ["max_ascension"] = 0, ["message"] = "Dread mode does not use ascension panel." };
        if (string.Equals(option, "confirm", System.StringComparison.OrdinalIgnoreCase) ||
            string.Equals(option, "embark", System.StringComparison.OrdinalIgnoreCase))
        {
            if (!string.IsNullOrWhiteSpace(seed))
            {
                if (!TryApplySeed(dreadScreen.Lobby, seed.Trim()))
                    return Error($"Failed to apply dread run seed '{seed.Trim()}'");
            }
            return ClickMenuButtonField(dreadScreen, "_embarkButton", "Embarking on dread run", "Embark button not available — select a character first");
        }
        var rotatingBtn = GetInstanceFieldValue(dreadScreen, "_rotatingCharacterButton") as NCharacterSelectButton;
        if (string.Equals(option, "RANDOM_CHARACTER", System.StringComparison.OrdinalIgnoreCase) ||
            string.Equals(option, "ROTATING_CHARACTER", System.StringComparison.OrdinalIgnoreCase) ||
            string.Equals(option, "random", System.StringComparison.OrdinalIgnoreCase))
        {
            if (rotatingBtn != null && IsNodeVisible(rotatingBtn) && !rotatingBtn.IsLocked)
            {
                rotatingBtn.Select();
                return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = "Selected Rotating Character (Dread). Use 'confirm' to embark." };
            }
        }
        var buttons = FindAll<NCharacterSelectButton>(dreadScreen);
        foreach (var btn in buttons)
        {
            if (btn.IsRandom || (rotatingBtn != null && ReferenceEquals(btn, rotatingBtn)))
                continue;
            if (btn.Character != null && (
                string.Equals(btn.Character.Id.Entry, option, System.StringComparison.OrdinalIgnoreCase) ||
                string.Equals(SafeGetText(() => btn.Character.Title), option, System.StringComparison.OrdinalIgnoreCase)))
            {
                if (btn.IsLocked)
                    return Error($"Character '{option}' is locked");
                btn.Select();
                return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = $"Selected {SafeGetText(() => btn.Character.Title)} (Dread). Use 'confirm' to embark." };
            }
        }
        return Error($"Character '{option}' not found on Dread screen.");
    }

    private static Dictionary<string, object?>? TryHandleQueuedTimelineUnlock(NTimelineScreen timelineScreen)
    {
        bool isQueued;
        try
        {
            isQueued = timelineScreen.IsScreenQueued();
        }
        catch (System.ObjectDisposedException)
        {
            return new Dictionary<string, object?>
            {
                ["status"] = "ok",
                ["message"] = "Timeline changed while checking queued unlocks; retry after the next state poll",
                ["retry"] = true
            };
        }

        if (!isQueued)
            return null;

        var queuedScreen = TryPeekQueuedTimelineScreen(timelineScreen);
        var queuedType = queuedScreen?.GetType().Name ?? "unlock";
        var queuedEpochIds = GetQueuedTimelineEpochIds(queuedScreen);
        var alreadyRevealed = queuedEpochIds
            .Where(id => string.Equals(GetProgressEpochState(id), "Revealed", System.StringComparison.OrdinalIgnoreCase))
            .Distinct(System.StringComparer.OrdinalIgnoreCase)
            .ToList();

        if (alreadyRevealed.Count > 0)
        {
            var alreadyRevealedSet = new HashSet<string>(alreadyRevealed, System.StringComparer.OrdinalIgnoreCase);
            var pendingEpochIds = queuedEpochIds
                .Where(id => !alreadyRevealedSet.Contains(id))
                .Distinct(System.StringComparer.OrdinalIgnoreCase)
                .ToList();

            return new Dictionary<string, object?>
            {
                ["status"] = "ok",
                ["message"] = "Queued timeline unlock references already revealed epochs; not opening it to avoid an invalid unlock path",
                ["queued_unlock_type"] = queuedType,
                ["already_revealed_epoch_ids"] = alreadyRevealed,
                ["pending_epoch_ids"] = pendingEpochIds,
                ["manual_action_required"] = pendingEpochIds.Count > 0,
                ["done"] = true
            };
        }

        if (string.Equals(queuedType, "NUnlockTimelineScreen", System.StringComparison.Ordinal) &&
            IsTimelineScreenBusy(timelineScreen))
        {
            return new Dictionary<string, object?>
            {
                ["status"] = "ok",
                ["message"] = "Timeline expansion is queued, but the timeline is still animating; retry after the next state poll",
                ["queued_unlock_type"] = queuedType,
                ["pending_epoch_ids"] = queuedEpochIds,
                ["retry"] = true
            };
        }

        try
        {
            timelineScreen.OpenQueuedScreen();
            return new Dictionary<string, object?>
            {
                ["status"] = "ok",
                ["message"] = $"Opening queued {queuedType}",
                ["queued_unlock_type"] = queuedType,
                ["pending_epoch_ids"] = queuedEpochIds
            };
        }
        catch (System.ObjectDisposedException)
        {
            return new Dictionary<string, object?>
            {
                ["status"] = "ok",
                ["message"] = "Timeline changed before the queued unlock could open; retry after the next state poll",
                ["queued_unlock_type"] = queuedType,
                ["retry"] = true
            };
        }
        catch (System.Exception ex)
        {
            return new Dictionary<string, object?>
            {
                ["status"] = "ok",
                ["message"] = $"Skipped queued {queuedType}: {ex.Message}",
                ["queued_unlock_type"] = queuedType,
                ["retry"] = true
            };
        }
    }

    private static object? TryPeekQueuedTimelineScreen(NTimelineScreen timelineScreen)
    {
        try
        {
            var queue = GetInstanceFieldValue(timelineScreen, "_unlockScreens");
            if (queue == null)
                return null;

            var count = queue.GetType().GetProperty("Count")?.GetValue(queue) as int?;
            if (count <= 0)
                return null;

            return queue.GetType().GetMethod("Peek")?.Invoke(queue, null);
        }
        catch
        {
            return null;
        }
    }

    private static bool IsTimelineScreenBusy(NTimelineScreen timelineScreen)
    {
        try
        {
            var isUiVisible = GetInstanceFieldValue(timelineScreen, "_isUiVisible") as bool?;
            if (isUiVisible == false)
                return true;

            var inputBlocker = GetInstanceFieldValue(timelineScreen, "_inputBlocker") as Control;
            if (inputBlocker != null && IsNodeVisible(inputBlocker))
                return true;
        }
        catch (System.ObjectDisposedException)
        {
            return true;
        }

        return false;
    }

    private static List<string> GetQueuedTimelineEpochIds(object? queuedScreen)
    {
        var ids = new List<string>();
        if (queuedScreen == null)
            return ids;

        AddEpochIdsFromObject(GetInstanceFieldValue(queuedScreen, "_epoch"), ids);
        AddEpochIdsFromObject(GetInstanceFieldValue(queuedScreen, "_unlockedEpochs"), ids);
        AddEpochIdsFromObject(GetInstanceFieldValue(queuedScreen, "_erasToUnlock"), ids);

        return ids.Distinct(System.StringComparer.OrdinalIgnoreCase).ToList();
    }

    private static void AddEpochIdsFromObject(object? value, List<string> ids)
    {
        if (value == null)
            return;

        if (value is string id)
        {
            ids.Add(id);
            return;
        }

        if (value is System.Collections.IEnumerable enumerable && value is not string)
        {
            foreach (var item in enumerable)
                AddEpochIdsFromObject(item, ids);
            return;
        }

        var model = value.GetType().GetProperty("Model")?.GetValue(value) ?? value;
        var modelId = model.GetType().GetProperty("Id")?.GetValue(model)?.ToString();
        if (!string.IsNullOrEmpty(modelId))
            ids.Add(modelId);
    }

    private static string? GetProgressEpochState(string epochId)
    {
        try
        {
            var progress = MegaCrit.Sts2.Core.Saves.SaveManager.Instance?.Progress;
            return progress?.Epochs
                .FirstOrDefault(epoch => string.Equals(epoch.Id, epochId, System.StringComparison.OrdinalIgnoreCase))
                ?.State
                .ToString();
        }
        catch
        {
            return null;
        }
    }

    private static List<string> GetProgressEpochIdsByState(params string[] states)
    {
        var stateSet = new HashSet<string>(states, System.StringComparer.OrdinalIgnoreCase);
        try
        {
            var progress = MegaCrit.Sts2.Core.Saves.SaveManager.Instance?.Progress;
            if (progress == null)
                return new List<string>();

            return progress.Epochs
                .Where(epoch => stateSet.Contains(epoch.State.ToString()))
                .Select(epoch => epoch.Id)
                .ToList();
        }
        catch
        {
            return new List<string>();
        }
    }

    private static Dictionary<string, object?> ClickMenuButtonField(
        object owner,
        string fieldName,
        string successMessage,
        string? disabledMessage = null)
    {
        var btn = GetInstanceFieldValue(owner, fieldName);
        if (btn is NClickableControl clickable)
        {
            if (!clickable.Visible || !clickable.IsVisibleInTree())
                return Error(disabledMessage ?? $"Option '{fieldName}' is not available");

            if (!clickable.IsEnabled)
                return Error(disabledMessage ?? $"Option '{fieldName}' is not available");

            clickable.ForceClick();
            return new Dictionary<string, object?> { ["status"] = "ok", ["message"] = successMessage };
        }

        return Error($"Could not find button '{fieldName}'");
    }
}
