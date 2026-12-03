#!/usr/bin/env python3
"""Ask the current controller whether Claude should continue after a Stop hook."""
import json
import os
import sys
import urllib.request
import uuid


def main():
    epoch = os.environ.get('CELESTE_CLAUDE_STOP_EPOCH')
    if not epoch:
        return
    try:
        event = json.load(sys.stdin)
        port = os.environ.get('MCP_PORT', '47780')
        data = json.dumps({
            'engine': 'claude',
            'hook_event_name': 'Stop',
            'session_id': event['session_id'],
            'epoch': epoch,
            'request_id': uuid.uuid4().hex,
        }).encode('utf-8')
        request = urllib.request.Request(f'http://host.docker.internal:{port}/gate', data=data,
                                         headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(request, timeout=3) as response:
            decision = json.load(response)
        if decision.get('continue') is True:
            print(json.dumps({'decision': 'block', 'reason': decision['reason']}, ensure_ascii=False))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        # Unavailable or invalid authorization lets the native turn end.
        return


if __name__ == '__main__':
    main()
