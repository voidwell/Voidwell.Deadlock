# syntax=docker/dockerfile:1.7-labs

# --- Build (restore + publish) ---
FROM mcr.microsoft.com/dotnet/sdk:10.0 AS build
WORKDIR /app

COPY Directory.Build.props Directory.Packages.props ./
COPY --parents ./src/**/*.csproj ./

RUN --mount=type=cache,target=/root/.nuget/packages \
    dotnet restore --nologo ./src/Voidwell.Deadlock.Api/Voidwell.Deadlock.Api.csproj

COPY . .

RUN --mount=type=cache,target=/root/.nuget/packages \
    dotnet publish -c Release -o /app/publish ./src/Voidwell.Deadlock.Api/Voidwell.Deadlock.Api.csproj

# --- Runtime ---
# Must match the TargetFramework in Directory.Build.props: a net10.0 app doesn't start on a runtime image that only has .NET 11.
FROM mcr.microsoft.com/dotnet/aspnet:10.0
WORKDIR /app

COPY --from=build /app/publish ./

ENV ASPNETCORE_URLS=http://*:5000
EXPOSE 5000

ENTRYPOINT ["sh", "-c", "exec dotnet Voidwell.Deadlock.Api.dll"]
