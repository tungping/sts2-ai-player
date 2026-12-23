using System;
using System.Collections;
using System.Collections.Generic;
using System.Linq;
using System.Net;
using System.Reflection;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Entities.Potions;
using MegaCrit.Sts2.Core.HoverTips;
using MegaCrit.Sts2.Core.Models;

namespace STS2_MCP;

public static partial class McpMod
{
    private static readonly object _catalogCacheLock = new();
    private static Dictionary<string, object?>? _fullCatalogStaticCache;

    private static void HandleGetCatalog(HttpListenerRequest request, HttpListenerResponse response)
    {
        var rawType = (request.QueryString["type"] ?? request.QueryString["item_type"] ?? "all").Trim().ToLowerInvariant();
        var poolFilter = (request.QueryString["pool"] ?? "").Trim();

        try
        {
            var dataTask = RunOnMainThread(() => BuildCatalogResponse(rawType, poolFilter), timeoutMs: 30000);
            SendJson(response, dataTask.GetAwaiter().GetResult());
        }
        catch (TimeoutException tex)
        {
            SendError(response, 504, $"Catalog export timed out: {tex.Message}");
        }
        catch (Exception ex)
        {
            SendError(response, 500, $"Failed to export catalog: {ex.Message}");
        }
    }

    private static IEnumerable<T> EnumerateModelDbCollection<T>(params string[] preferredPropertyNames) where T : class
    {
        var modelDbType = typeof(ModelDb);
        const BindingFlags StaticFlags = BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Static;

        foreach (var propName in preferredPropertyNames)
        {
            try
            {
                var prop = modelDbType.GetProperty(propName, StaticFlags);
                if (prop != null && prop.GetValue(null) is IEnumerable enumerable)
                {
                    var items = enumerable.OfType<T>().ToList();
                    if (items.Count > 0)
                        return items;
                }
            }
            catch { }
        }

        // Fallback: scan static properties returning IEnumerable<T>
        try
        {
            foreach (var prop in modelDbType.GetProperties(StaticFlags))
            {
                if (prop.GetIndexParameters().Length != 0)
                    continue;
                if (!typeof(IEnumerable<T>).IsAssignableFrom(prop.PropertyType))
                    continue;
                try
                {
                    if (prop.GetValue(null) is IEnumerable<T> typedSeq)
                    {
                        var items = typedSeq.Where(x => x != null).ToList();
                        if (items.Count > 0)
                            return items;
                    }
                }
                catch { }
            }
        }
        catch { }

        return Array.Empty<T>();
    }

    private static object? TryReadModelProperty(object instance, params string[] names)
    {
        if (instance == null)
            return null;
        var t = instance.GetType();
        const BindingFlags InstFlags = BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Instance;
        foreach (var name in names)
        {
            try
            {
                var prop = t.GetProperty(name, InstFlags);
                if (prop != null && prop.GetIndexParameters().Length == 0)
                {
                    var val = prop.GetValue(instance);
                    if (val != null)
                        return val;
                }
            }
            catch { }
        }
        return null;
    }

    private static string? TryReadModelTextProperty(object instance, params string[] names)
    {
        foreach (var name in names)
        {
            var raw = TryReadModelProperty(instance, name);
            if (raw == null)
                continue;
            var text = SafeGetText(() => raw);
            if (!string.IsNullOrWhiteSpace(text))
                return text.Replace("\n", " ").Trim();
        }
        return null;
    }

    private static List<Dictionary<string, object?>> TryReadHoverTips(object instance, params string[] names)
    {
        foreach (var name in names)
        {
            var raw = TryReadModelProperty(instance, name);
            if (raw is IEnumerable<IHoverTip> tips)
            {
                try
                {
                    return BuildHoverTips(tips);
                }
                catch { }
            }
        }
        return new List<Dictionary<string, object?>>();
    }

    private static List<Dictionary<string, object?>> BuildCatalogCards()
    {
        var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        var list = new List<Dictionary<string, object?>>();

        foreach (var card in ModelDb.AllCards)
        {
            if (card == null)
                continue;
            var id = SafeGetText(() => card.Id.Entry);
            if (string.IsNullOrWhiteSpace(id) || !seen.Add(id))
                continue;

            var baseVariant = BuildWikiCardVariant(card, "base");
            baseVariant["target_type"] = SafeGetText(() => card.TargetType);

            var upgraded = SafeBuildUpgradedCardPreview(card);
            Dictionary<string, object?>? upgradedVariant;
            if (upgraded != null)
            {
                upgradedVariant = BuildWikiCardVariant(upgraded, "upgraded");
                upgradedVariant["target_type"] = SafeGetText(() => upgraded.TargetType);
            }
            else if (card.IsUpgradable)
            {
                upgradedVariant = new Dictionary<string, object?>
                {
                    ["variant"] = "upgraded",
                    ["description"] = SafeGetText(() => card.GetDescriptionForUpgradePreview())?.Replace("\n", " "),
                    ["preview_available"] = false
                };
            }
            else
            {
                upgradedVariant = null;
            }

            list.Add(new Dictionary<string, object?>
            {
                ["id"] = id,
                ["name"] = SafeGetText(() => card.Title) ?? id,
                ["type"] = SafeGetText(() => card.Type),
                ["rarity"] = SafeGetText(() => card.Rarity),
                ["pool"] = SafeGetText(() => card.Pool?.Id.Entry),
                ["is_colorless"] = card.Pool?.IsColorless ?? false,
                ["target_type"] = SafeGetText(() => card.TargetType),
                ["is_upgradable"] = card.IsUpgradable,
                ["max_upgrade_level"] = card.MaxUpgradeLevel,
                ["base"] = baseVariant,
                ["upgraded"] = upgradedVariant
            });
        }

        return list.OrderBy(c => c["id"] as string ?? "", StringComparer.OrdinalIgnoreCase).ToList();
    }

    private static List<Dictionary<string, object?>> BuildCatalogRelics()
    {
        var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        var list = new List<Dictionary<string, object?>>();

        foreach (var relic in ModelDb.AllRelics)
        {
            if (relic == null)
                continue;
            var id = SafeGetText(() => relic.Id.Entry);
            if (string.IsNullOrWhiteSpace(id) || !seen.Add(id))
                continue;

            var poolObj = TryReadModelProperty(relic, "Pool");
            string? poolId = poolObj != null ? TryReadModelTextProperty(poolObj, "Id") : null;
            if (poolObj != null && string.IsNullOrEmpty(poolId))
            {
                var idObj = TryReadModelProperty(poolObj, "Id");
                if (idObj != null)
                    poolId = TryReadModelTextProperty(idObj, "Entry");
            }

            list.Add(new Dictionary<string, object?>
            {
                ["id"] = id,
                ["name"] = SafeGetText(() => relic.Title) ?? id,
                ["rarity"] = SafeGetText(() => relic.Rarity),
                ["pool"] = poolId,
                ["description"] = SafeGetText(() => relic.DynamicDescription)?.Replace("\n", " "),
                ["keywords"] = BuildHoverTips(relic.HoverTipsExcludingRelic)
            });
        }

        return list.OrderBy(r => r["id"] as string ?? "", StringComparer.OrdinalIgnoreCase).ToList();
    }

    private static List<Dictionary<string, object?>> BuildCatalogPotions()
    {
        var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        var list = new List<Dictionary<string, object?>>();

        foreach (var potion in EnumerateModelDbCollection<PotionModel>("AllPotions", "Potions"))
        {
            var id = SafeGetText(() => potion.Id.Entry);
            if (string.IsNullOrWhiteSpace(id) || !seen.Add(id))
                continue;

            var poolObj = TryReadModelProperty(potion, "Pool");
            string? poolId = null;
            if (poolObj != null)
            {
                var idObj = TryReadModelProperty(poolObj, "Id");
                poolId = idObj != null ? TryReadModelTextProperty(idObj, "Entry") : TryReadModelTextProperty(poolObj, "Id");
            }

            list.Add(new Dictionary<string, object?>
            {
                ["id"] = id,
                ["name"] = SafeGetText(() => potion.Title) ?? id,
                ["rarity"] = TryReadModelTextProperty(potion, "Rarity"),
                ["pool"] = poolId,
                ["usage"] = SafeGetText(() => potion.Usage),
                ["can_use_in_combat"] = potion.Usage == PotionUsage.CombatOnly || potion.Usage == PotionUsage.AnyTime,
                ["target_type"] = SafeGetText(() => potion.TargetType),
                ["description"] = SafeGetText(() => potion.DynamicDescription)?.Replace("\n", " "),
                ["keywords"] = BuildHoverTips(potion.ExtraHoverTips)
            });
        }

        return list.OrderBy(p => p["id"] as string ?? "", StringComparer.OrdinalIgnoreCase).ToList();
    }

    private static List<Dictionary<string, object?>> BuildCatalogEnchantments()
    {
        var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        var list = new List<Dictionary<string, object?>>();

        foreach (var ench in EnumerateModelDbCollection<EnchantmentModel>("AllEnchantments", "Enchantments"))
        {
            var id = SafeGetText(() => ench.Id.Entry);
            if (string.IsNullOrWhiteSpace(id) || !seen.Add(id))
                continue;

            var desc = TryReadModelTextProperty(ench, "DynamicDescription", "Description", "StaticDescription");
            var showAmountObj = TryReadModelProperty(ench, "ShowAmount", "IsStackable");

            list.Add(new Dictionary<string, object?>
            {
                ["id"] = id,
                ["name"] = TryReadModelTextProperty(ench, "Title", "Name") ?? id,
                ["description"] = desc,
                ["is_stackable"] = showAmountObj is bool b ? b : (bool?)null,
                ["keywords"] = TryReadHoverTips(ench, "ExtraHoverTips", "HoverTips")
            });
        }

        return list.OrderBy(e => e["id"] as string ?? "", StringComparer.OrdinalIgnoreCase).ToList();
    }

    private static List<Dictionary<string, object?>> BuildCatalogActs()
    {
        var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        var list = new List<Dictionary<string, object?>>();

        foreach (var act in EnumerateModelDbCollection<ActModel>("Acts", "AllActs"))
        {
            var actId = SafeGetText(() => act.Id.Entry);
            if (string.IsNullOrWhiteSpace(actId) || !seen.Add(actId))
                continue;

            list.Add(new Dictionary<string, object?>
            {
                ["act_id"] = actId,
                ["act_title"] = SafeGetText(() => act.Title) ?? actId,
                ["number_of_weak_encounters"] = GetActWeakEncounterCount(act, actId),
                ["pools"] = new Dictionary<string, object?>
                {
                    ["weak"] = SerializeEncounterPool(act.AllWeakEncounters),
                    ["regular"] = SerializeEncounterPool(act.AllRegularEncounters),
                    ["elite"] = SerializeEncounterPool(act.AllEliteEncounters),
                    ["boss"] = SerializeEncounterPool(act.AllBossEncounters)
                }
            });
        }

        return list.OrderBy(a => a["act_id"] as string ?? "", StringComparer.OrdinalIgnoreCase).ToList();
    }

    private static Dictionary<string, object?> GetOrBuildFullCatalogCache()
    {
        lock (_catalogCacheLock)
        {
            if (_fullCatalogStaticCache != null)
                return _fullCatalogStaticCache;

            var cards = BuildCatalogCards();
            var relics = BuildCatalogRelics();
            var potions = BuildCatalogPotions();
            var enchantments = BuildCatalogEnchantments();
            var acts = BuildCatalogActs();

            _fullCatalogStaticCache = new Dictionary<string, object?>
            {
                ["cards"] = cards,
                ["relics"] = relics,
                ["potions"] = potions,
                ["enchantments"] = enchantments,
                ["acts"] = acts
            };
            return _fullCatalogStaticCache;
        }
    }

    private static Dictionary<string, object?> BuildCatalogResponse(string rawType, string poolFilter)
    {
        var normalizedType = rawType switch
        {
            "" or "all" or "any" => "all",
            "card" or "cards" => "cards",
            "relic" or "relics" => "relics",
            "potion" or "potions" => "potions",
            "enchantment" or "enchantments" => "enchantments",
            "act" or "acts" or "encounter" or "encounters" => "acts",
            _ => null
        };

        if (normalizedType == null)
            return Error("type must be one of: all, cards, relics, potions, enchantments, acts.");

        var full = GetOrBuildFullCatalogCache();
        var cards = (List<Dictionary<string, object?>>)full["cards"]!;
        var relics = (List<Dictionary<string, object?>>)full["relics"]!;
        var potions = (List<Dictionary<string, object?>>)full["potions"]!;
        var enchantments = (List<Dictionary<string, object?>>)full["enchantments"]!;
        var acts = (List<Dictionary<string, object?>>)full["acts"]!;

        if (!string.IsNullOrWhiteSpace(poolFilter))
        {
            cards = cards.Where(c =>
            {
                var p = c["pool"] as string ?? "";
                bool isColorless = c["is_colorless"] is bool b && b;
                if (poolFilter.Equals("colorless", StringComparison.OrdinalIgnoreCase))
                    return isColorless || p.IndexOf("colorless", StringComparison.OrdinalIgnoreCase) >= 0;
                return p.IndexOf(poolFilter, StringComparison.OrdinalIgnoreCase) >= 0;
            }).ToList();
        }

        var response = new Dictionary<string, object?>
        {
            ["status"] = "ok",
            ["scope"] = "full_model_db_static_catalog",
            ["build_id"] = GetGameBuildId(),
            ["mod_version"] = Version,
            ["type"] = normalizedType,
            ["pool_filter"] = string.IsNullOrWhiteSpace(poolFilter) ? null : poolFilter,
            ["counts"] = new Dictionary<string, object?>
            {
                ["cards"] = cards.Count,
                ["relics"] = relics.Count,
                ["potions"] = potions.Count,
                ["enchantments"] = enchantments.Count,
                ["acts"] = acts.Count
            }
        };

        if (normalizedType is "all" or "cards")
            response["cards"] = cards;
        if (normalizedType is "all" or "relics")
            response["relics"] = relics;
        if (normalizedType is "all" or "potions")
            response["potions"] = potions;
        if (normalizedType is "all" or "enchantments")
            response["enchantments"] = enchantments;
        if (normalizedType is "all" or "acts")
            response["acts"] = acts;

        return response;
    }
}
