#!/usr/bin/env python3
"""Assistant Campus Connecte pour Linux/NetworkManager. Aucun secret propre au script."""
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import random
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import uuid

HERE = Path(__file__).resolve().parent
SSID = 'Campus Connecte'
REPAIR_ALLOWED = set()
ACTIVATION_WAIT = 90
DHCP_TIMEOUT = 30


def command(args, check=True, interactive=False, timeout=35):
    result = subprocess.run(args, text=True, stdout=None if interactive else subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            env={**os.environ, 'LC_ALL': 'C'}, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError((result.stderr or 'Commande refusee ou connexion impossible.').strip())
    return result


def nm(*args, wait=20, **kwargs):
    # Le garde-fou Python doit laisser nmcli terminer son propre delai.
    kwargs.setdefault('timeout', wait + 15)
    return command(['nmcli', '--wait', str(wait), *args], **kwargs)


def alternate_ap(device, since):
    """Proposer une borne Campus absente des essais de cette activation."""
    try:
        log = command(['journalctl', '-b', '-u', 'wpa_supplicant', '--since', f'@{since}',
                       '--no-pager', '-o', 'cat', '-g', 'Trying to authenticate with',
                       '-n', '100'], timeout=4)
        attempted = {line.split('Trying to authenticate with ', 1)[1].split(' ')[0].upper()
                     for line in log.stdout.splitlines()
                     if line.startswith(device + ': ') and 'Trying to authenticate with ' in line
                     and f"SSID='{SSID}'" in line}
        if not attempted:
            return None
        rows = nm('-t', '-e', 'no', '-f', 'SSID,BSSID,FREQ,SIGNAL,SECURITY',
                  'device', 'wifi', 'list', 'ifname', device, '--rescan', 'no', wait=4)
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return None
    candidates = []
    for row in rows.stdout.splitlines():
        match = re.fullmatch(re.escape(SSID) + r':((?:[\da-fA-F]{2}:){5}[\da-fA-F]{2}):(\d+) MHz:(\d+):(.+)', row)
        if match:
            bssid, freq, signal_level, security = match.groups()
            if bssid.upper() not in attempted and '802.1X' in security.split():
                candidates.append((int(signal_level), freq, bssid))
    return max(candidates, default=None)


def activate(profile, device, ask=False):
    options = ('--ask',) if ask else ()
    args = (*options, 'connection', 'up', 'uuid', profile, 'ifname', device)
    missing = 'The Wi-Fi network could not be found'
    try:
        since = int(time.time())
        result = nm(*args, wait=ACTIVATION_WAIT, interactive=ask, check=False)
        if ask and result.returncode == 4 and missing in (result.stderr or ''):
            candidate = alternate_ap(device, since)
            if candidate and not active(device):
                level, freq, bssid = candidate
                print(f'Association échouée. Autre borne Campus disponible à {freq} MHz (signal {level}/100).')
                if input('Essayer cette borne une fois avec le même profil ? [o/N] ').strip().lower() == 'o':
                    if active(device):
                        raise RuntimeError('Un profil est redevenu actif. Nouvel essai annulé.')
                    result = nm(*args, 'ap', bssid, wait=ACTIVATION_WAIT, interactive=True, check=False)
        if ask and result.returncode and missing in (result.stderr or ''):
            raise RuntimeError(
                'Impossible de rejoindre Campus Connecte (ssid-not-found). '
                'Même si le réseau est visible, la borne peut ne pas répondre à temps. '
                'Une nouvelle demande de mot de passe ne prouve pas un refus du compte. '
                'Réessayez près d’une autre borne Campus.')
        if ask and result.returncode and result.stderr:
            print(result.stderr.strip(), file=sys.stderr)
        return result
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError('Activation Wi-Fi sans reponse dans le delai imparti. '
                           'Verifiez NetworkManager, le signal et le compte Campus.') from exc


def activation_error(result, state, reason):
    message = (f'Delai d\'activation depasse ({ACTIVATION_WAIT} secondes).'
               if result.returncode == 3 else 'Activation Wi-Fi non aboutie.')
    return RuntimeError(f'{message} Etat NetworkManager : {state} ; raison : {reason}. '
                        'Verifiez le signal, le compte et le certificat. '
                        'Aucune IP statique forcee.')


def field(name, *args):
    return nm('-g', name, *args).stdout.strip()


def active(device):
    return field('GENERAL.CON-UUID', 'device', 'show', device).replace('--', '')


def connection_state(device):
    """Pas de ping global : les essais TCP sont lies a l'adresse de cette interface."""
    data = json.loads(command(['ip', '-j', '-4', 'address', 'show', 'dev', device]).stdout)
    addresses = [ipaddress.ip_address(a['local']) for d in data for a in d.get('addr_info', [])
                 if a.get('family') == 'inet']
    valid = [a for a in addresses if not a.is_link_local and not a.is_loopback]
    if not valid:
        return 'apipa' if any(a.is_link_local for a in addresses) else 'no-address'
    for address in valid:
        for host in ('1.1.1.1', '8.8.8.8'):
            try:
                with socket.socket() as client:
                    client.settimeout(1)
                    client.bind((str(address), 0))
                    # Linux : impose aussi l'interface si les privileges le permettent.
                    try:
                        client.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, device.encode() + b'\0')
                    except PermissionError:
                        pass
                    client.connect((host, 443))
                    return 'online'
            except OSError:
                pass
    return 'uncertain'


def preserve(device):
    state = connection_state(device)
    if state == 'online':
        print('Connexion operationnelle : aucun changement.')
        return True
    if state == 'uncertain':
        if device in REPAIR_ALLOWED:
            return False
        keep = input('IP valide, Internet non confirme. Conserver ? [O/n] ').lower() != 'n'
        if not keep:
            REPAIR_ALLOWED.add(device)
        return keep
    return False


def choose(items, label):
    if not items:
        raise RuntimeError('Aucun element disponible : ' + label)
    for index, (_, title) in enumerate(items, 1):
        print(f'{index}. {title}')
    while True:
        value = input(label + ' (0 = annuler) : ')
        if value == '0':
            raise KeyboardInterrupt
        if value.isdigit() and 1 <= int(value) <= len(items):
            return items[int(value) - 1][0]


def wifi_device():
    rows = nm('-t', '-f', 'DEVICE,TYPE', 'device', 'status').stdout.splitlines()
    devices = [row.rsplit(':', 1)[0] for row in rows if row.endswith(':wifi')]
    return devices[0] if len(devices) == 1 else choose([(d, d) for d in devices], 'Interface Wi-Fi')


def profiles():
    found = []
    for ident in field('UUID', 'connection', 'show').splitlines():
        if field('connection.type', 'connection', 'show', 'uuid', ident) != '802-11-wireless':
            continue
        if field('802-11-wireless.ssid', 'connection', 'show', 'uuid', ident) != SSID:
            continue
        if field('connection.id', 'connection', 'show', 'uuid', ident).startswith('campuse-session-'):
            continue
        email = field('802-1x.identity', 'connection', 'show', 'uuid', ident)
        masked = email[:1] + '***@' + email.split('@', 1)[1] if '@' in email else 'compte enregistre'
        found.append((ident, masked))
    return found


def check_profile(profile):
    """Verifier le profil avant toute tentative de changement de reseau."""
    args = ('connection', 'show', 'uuid', profile)
    eap = field('802-1x.eap', *args).lower()
    inner = field('802-1x.phase2-auth', *args).lower()
    ca = field('802-1x.ca-cert', *args)
    if eap != 'ttls' or inner != 'pap' or not ca or ca == '--':
        raise RuntimeError('Profil Campus incomplet (TTLS/PAP et certificat CA requis). '
                           'Choisissez « Configurer/remplacer le compte » pour recreer le profil.')
    if ca.startswith('/') and not Path(ca).is_file():
        raise RuntimeError('Certificat CA du profil introuvable : ' + ca + '. '
                           'Recreez le profil via « Configurer/remplacer le compte ».')
    print('Etape 1/3 : profil TTLS/PAP et certificat CA presents.')


def candidate_range(zone):
    prefix = '.'.join(zone['gateway'].split('.')[:2])
    third = zone['active_octet3_range']
    fourth = zone['active_octet4_range']
    return f'{prefix}.{third[0]}.{fourth[0]}–{prefix}.{third[1]}.{fourth[1]}'


def configure_account():
    print('Configuration initiale/remplacement du compte avec l\'utilitaire fourni.')
    print('Les anciens profils Campus seront remplaces. Les certificats sont conserves dans la configuration.')
    if input('Continuer ? [o/N] ').lower() != 'o':
        return
    command([sys.executable, str(HERE / 'Enterprise_Network-linux-Maroc_Campus_Connecte.py')],
            interactive=True, timeout=None)


class Session:
    def __init__(self, device, original, previous=None):
        self.device, self.original = device, original
        self.previous = original if previous is None else previous
        self.temporary = None
        self.changed = False
        self.clone_name = None

    def prepare(self):
        name = 'campuse-session-' + str(uuid.uuid4())
        self.clone_name = name
        nm('connection', 'clone', '--temporary', 'uuid', self.original, name)
        self.temporary = field('connection.uuid', 'connection', 'show', 'id', name)
        nm('connection', 'modify', '--temporary', 'uuid', self.temporary,
           'connection.autoconnect', 'no')

    def try_dhcp(self):
        print(f'Etape 2/3 : association Wi-Fi, authentification et essai DHCP '
              f'(activation : {ACTIVATION_WAIT} s maximum, '
              f'dont DHCP : {DHCP_TIMEOUT} s)...')
        nm('connection', 'modify', '--temporary', 'uuid', self.temporary,
           'ipv4.method', 'auto', 'ipv4.addresses', '', 'ipv4.gateway', '',
           'ipv4.dns', '', 'ipv4.ignore-auto-dns', 'no', 'ipv4.dhcp-timeout', str(DHCP_TIMEOUT))
        self.changed = True
        result = activate(self.temporary, self.device, ask=True)
        current = active(self.device)
        if current == self.temporary and preserve(self.device):
            return True
        state = field('GENERAL.STATE', 'device', 'show', self.device)
        reason = field('GENERAL.REASON', 'device', 'show', self.device)
        # 70/100 : configuration IP / connexion active ; 5/6 : echec de configuration IP.
        # Un timeout seul ne prouve pas que l'authentification a reussi.
        dhcp_error = 'IP configuration could not be reserved' in (result.stderr or '')
        ip_stage = current == self.temporary and state.partition(' ')[0] in ('70', '100')
        if not (dhcp_error or ip_stage or reason.partition(' ')[0] in ('5', '6')):
            raise activation_error(result, state, reason)
        print('DHCP sans connexion utilisable : choix de la zone pour une IP statique. '
              'Une coupure Wi-Fi pendant DHCP peut aussi expliquer cet echec.')
        return False

    def apply(self, address, zone):
        nm('connection', 'modify', '--temporary', 'uuid', self.temporary,
           'ipv4.method', 'manual', 'ipv4.addresses', f"{address}/{zone['cidr']}",
           'ipv4.gateway', zone['gateway'], 'ipv4.dns', '8.8.8.8,8.8.4.4',
           'ipv4.ignore-auto-dns', 'yes', 'ipv4.may-fail', 'no', 'ipv4.dad-timeout', '3000')
        self.changed = True  # Avant la commande : meme une activation interrompue exige le nettoyage.
        result = activate(self.temporary, self.device, ask=True)
        if result.returncode:
            reason = field('GENERAL.REASON', 'device', 'show', self.device).split()[0]
            if reason not in ('5', '6'):
                raise RuntimeError('Activation refusee : verifiez compte, certificat et signal Wi-Fi.')

    def close(self):
        if not self.temporary:
            if self.clone_name:
                nm('connection', 'delete', 'id', self.clone_name, check=False)
            return
        errors = []
        try:
            current = active(self.device)
            # Ne pas deconnecter un autre reseau choisi entre-temps par l'utilisateur.
            if self.changed and current in ('', self.temporary) and self.previous:
                print('Retour au profil Wi-Fi precedent...')
                result = activate(self.previous, self.device)
                if result.returncode:
                    detail = (f'delai de {ACTIVATION_WAIT} secondes depasse'
                              if result.returncode == 3 else
                              (result.stderr or 'activation refusee').strip())
                    raise RuntimeError('Reconnexion au profil d\'origine impossible : ' + detail)
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            errors.append(str(exc))
        finally:
            try:
                nm('connection', 'delete', 'uuid', self.temporary)
            except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
                errors.append('Suppression du profil temporaire impossible : ' + str(exc))
        if errors:
            raise RuntimeError(' ; '.join(errors))


def choose_zone():
    zone_data = json.loads((HERE / 'zones.json').read_text(encoding='utf-8'))
    print('Choix de la zone et essais IP statiques (detection de conflit par NetworkManager).')
    return choose([(z, z['name'] + ' : ' + candidate_range(z)) for z in zone_data],
        'Votre zone sur le campus')


def choose_ip(zone, tested=()):
    gateway = ipaddress.IPv4Address(zone['gateway'])
    network = ipaddress.IPv4Network((gateway, zone['cidr']), strict=False)
    first, last = zone['active_octet3_range']
    low, high = zone['active_octet4_range']
    prefix = '.'.join(zone['gateway'].split('.')[:2])
    candidates = [f'{prefix}.{third}.{fourth}' for third in range(first, last + 1)
                  for fourth in range(low, high + 1)]
    available = [ip for ip in candidates if ip not in tested]
    if not available:
        raise RuntimeError('Aucune autre adresse dans cette zone.')
    proposed = random.choice(available)
    print(f'IP proposée : {proposed}')
    while True:
        value = input('Ton IPv4 (Entrée = accepter, 0 = annuler) : ').strip() or proposed
        if value == '0':
            raise KeyboardInterrupt
        try:
            address = ipaddress.IPv4Address(value)
        except ValueError:
            print('IPv4 invalide. Saisis une adresse complète, sans masque.')
            continue
        if value in tested:
            print('Adresse déjà essayée. Choisis une autre IP.')
            continue
        if (value not in available or address not in network or
                address in (gateway, network.network_address, network.broadcast_address)):
            print(f'Adresse hors plage. Utilise {prefix}.[{first}-{last}].[{low}-{high}].')
            continue
        return value


def repair(session, zone, ip):
    device = session.device
    print('Etape 3/3 : connexion Campus avec IP statique et contrôle des conflits.')
    tested = set()
    for _ in range(10):
        if not session.changed and active(device) == session.temporary and preserve(device):
            return
        if session.changed and active(device) == session.temporary and connection_state(device) == 'online':
            input('Connexion retablie. Entree ou Ctrl+C pour terminer la session : ')
            return
        if tested:
            print('Accès Internet non confirmé. Choisis une autre IP ou annule.')
            ip = choose_ip(zone, tested)
        tested.add(ip)
        print('Essai IP :', ip)
        session.apply(ip, zone)
        for _ in range(5):
            time.sleep(2)
            if active(device) == session.temporary and connection_state(device) == 'online':
                print('Connexion retablie. Gardez ce terminal ouvert pour cette session.')
                input('Entree ou Ctrl+C pour quitter et revenir au profil précédent : ')
                return
    print('Aucune connexion valide apres 10 essais. Fin de la session.')


def finish_session(session):
    original_error = sys.exc_info()[1]
    old = {sig: signal.signal(sig, signal.SIG_IGN) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        try:
            session.close()
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            if original_error is None:
                raise
            # Garder l'erreur initiale (ou l'interruption), et signaler aussi le nettoyage.
            print('Attention, nettoyage incomplet : ' + str(exc), file=sys.stderr)
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)


def main(diagnostic=False, static=False):
    if sys.platform != 'linux':
        raise RuntimeError('Cet assistant necessite Linux avec NetworkManager.')
    for binary in ('nmcli', 'ip'):
        if not shutil.which(binary):
            raise RuntimeError('Commande requise : ' + binary)
    if field('RUNNING', 'general') != 'running':
        raise RuntimeError('NetworkManager doit etre actif.')
    device = wifi_device()
    current = active(device)
    current_ssid = (field('802-11-wireless.ssid', 'connection', 'show', 'uuid', current)
                    if current else '')
    if diagnostic:
        print(f'Interface : {device} ; Wi-Fi actuel : {current_ssid or "aucun"}')
        for ident, masked in profiles():
            print('Compte Campus :', masked)
            try:
                check_profile(ident)
            except RuntimeError as exc:
                print('Profil a corriger :', exc)
        zones = json.loads((HERE / 'zones.json').read_text(encoding='utf-8'))
        print('Plages IP statiques disponibles :')
        for zone in zones:
            print(f"  {zone['name']} : {candidate_range(zone)} ; "
                  f"passerelle {zone['gateway']}/{zone['cidr']}")
        return
    if not static:
        static = choose([('auto', 'DHCP puis IP statique si nécessaire'),
                         ('static', 'IP statique directement, sans DHCP')], 'Mode réseau') == 'static'
    if not static and current_ssid == SSID and preserve(device):
        return
    available = profiles()
    if not available:
        configure_account()
        available = profiles()
    if not available:
        return
    profile = choose(available + [('new', 'Configurer/remplacer le compte')], 'Compte Campus')
    if profile == 'new':
        configure_account()
        return
    check_profile(profile)
    zone = None
    if static:
        print('Etape 2/3 : choisissez votre zone. L’authentification Wi-Fi reste obligatoire.')
        zone = choose_zone()
        ip = choose_ip(zone)
    if active(device) != current:
        raise RuntimeError('Le réseau actif a changé. Relancez campuse.')
    if current and (current != profile or static):
        if input('Le Wi-Fi actif sera interrompu. Continuer ? [o/N] ').lower() != 'o':
            return
    if not static and current == profile and preserve(device):
        return
    session = Session(device, profile, previous=current)
    try:
        session.prepare()
        if not static and session.try_dhcp():
            input('Connexion conservee. Gardez ce terminal ouvert. '
                  'Entree ou Ctrl+C pour terminer et revenir au profil précédent : ')
            return
        if not static:
            zone = choose_zone()
            ip = choose_ip(zone)
        repair(session, zone, ip)
    finally:
        finish_session(session)


def interrupted(signum, frame):
    raise KeyboardInterrupt


if __name__ == '__main__':
    try:
        if len(sys.argv) > 2 or (len(sys.argv) == 2 and sys.argv[1] not in ('--diagnostic', '--statique')):
            raise RuntimeError('Usage : campuse [--diagnostic | --statique]')
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, interrupted)
        lockdir = Path.home() / '.cache' / 'campuse'
        lockdir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (lockdir / 'session.lock').open('w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            main(diagnostic='--diagnostic' in sys.argv, static='--statique' in sys.argv)
    except BlockingIOError:
        print('Une session campuse est deja ouverte.', file=sys.stderr)
        sys.exit(1)
    except (KeyboardInterrupt, EOFError):
        print('\nSession terminee.')
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        print('Erreur :', exc, file=sys.stderr)
        sys.exit(1)
