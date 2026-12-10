function Test-FfaPython {
 param([string]$Executable,[switch]$BootstrapModules,[switch]$CurrentSQLite)
 $probe='import sys,struct; assert sys.version_info[:3]==(3,12,3) and struct.calcsize("P")==8'
 if($BootstrapModules){$probe+='; import venv,ensurepip,ssl'}
 if($CurrentSQLite){$probe+='; import sqlite3; assert sqlite3.sqlite_version_info >= (3,51,3)'}
 $savedPreference=$ErrorActionPreference
 try{
  $ErrorActionPreference='Continue'
  & $Executable -I -c $probe 2>$null | Out-Null
  return $LASTEXITCODE -eq 0
 }finally{$ErrorActionPreference=$savedPreference}
}
