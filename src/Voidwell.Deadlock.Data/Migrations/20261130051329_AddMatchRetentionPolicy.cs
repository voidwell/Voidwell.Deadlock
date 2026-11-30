using Microsoft.EntityFrameworkCore.Migrations;

#nullable disable

namespace Voidwell.Deadlock.Data.Migrations
{
    /// <summary>
    /// Keeps 12 months of match data. TimescaleDB drops whole chunks once their newest row is older than that, so
    /// match and match_player (1 month chunks) can hold up to a month more, and the item and stat tables (1 day chunks)
    /// up to a day more. The rollup tables are not covered.
    /// </summary>
    public partial class AddMatchRetentionPolicy : Migration
    {
        private static readonly string[] Tables = ["match", "match_player", "match_player_item", "match_player_stat"];

        /// <inheritdoc />
        protected override void Up(MigrationBuilder migrationBuilder)
        {
            foreach (var table in Tables)
            {
                migrationBuilder.Sql($"SELECT add_retention_policy('{table}', drop_after => INTERVAL '12 months', if_not_exists => true);");
            }
        }

        /// <inheritdoc />
        protected override void Down(MigrationBuilder migrationBuilder)
        {
            foreach (var table in Tables)
            {
                migrationBuilder.Sql($"SELECT remove_retention_policy('{table}', if_exists => true);");
            }
        }
    }
}
