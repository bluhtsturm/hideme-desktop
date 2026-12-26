// Added for hide.me Desktop (2026-12-26), not a part of the original hide.me CLI 0.9.14

package connection

import (
	"encoding/json"
	"errors"
	"reflect"
)

// Patch decodes a partial JSON configuration on top of a copy of c. c gets updated only when the whole patch is valid, a rejected one leaves no traces.
// Rest, WireGuard, DoH and Plain are updated in place because they're held by their corresponding structs.
// The names of changed attributes are returned for logging purposes. Their values may be secrets, so those must not be logged.
func ( c *Config ) Patch( decoder *json.Decoder ) ( changed []string, err error ) {
	snapshot, err := json.Marshal( c )
	if err != nil { return }
	patched := &Config{}																														// A JSON round-trip makes sure that slices are not shared with c
	if err = json.Unmarshal( snapshot, patched ); err != nil { return }
	if c.Rest != nil { patched.Rest.Filter.AccessToken = c.Rest.Filter.AccessToken }															// The only attribute JSON does not carry
	if err = decoder.Decode( patched ); err != nil { return }

	current, next := reflect.ValueOf( c ).Elem(), reflect.ValueOf( patched ).Elem()
	for i := range current.NumField() {
		if next.Field( i ).IsNil() && !current.Field( i ).IsNil() { return nil, errors.New( current.Type().Field( i ).Name + " must not be null" ) }
	}
	for i := range current.NumField() {
		currentSection, nextSection, name := current.Field( i ), next.Field( i ), current.Type().Field( i ).Name
		if nextSection.IsNil() { continue }
		if currentSection.IsNil() { currentSection.Set( nextSection ); changed = append( changed, name ); continue }
		for j := range currentSection.Elem().NumField() {
			if reflect.DeepEqual( currentSection.Elem().Field( j ).Interface(), nextSection.Elem().Field( j ).Interface() ) { continue }
			changed = append( changed, name + "." + currentSection.Elem().Type().Field( j ).Name )
		}
		currentSection.Elem().Set( nextSection.Elem() )
	}
	return
}
